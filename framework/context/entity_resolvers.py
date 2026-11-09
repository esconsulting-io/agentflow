"""
Entity Resolver Registry — @entity_resolver decorator.

Provides pluggable resolution of canonical @ mention context refs. Each
resolver handles a ``ref_system`` key (e.g. "crm", "slack") and returns
a list of entity context dicts suitable for injection into the user turn
via ``build_llm_input_with_context_tags``.

Usage:
    from framework.context.entity_resolvers import entity_resolver

    @entity_resolver("crm")
    async def resolve_crm_entities(refs: list[dict]) -> list[dict]:
        ...
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
import inspect
import json
from typing import Any

from framework.logging.enhanced_logger import get_logger
from framework.mentions.defaults import get_builtin_mention_definitions
from framework.security.redaction import redact_text

logger = get_logger()

EntityResolverFn = Callable[[list[dict[str, Any]]], Coroutine[Any, Any, list[dict[str, Any]]]]

_resolvers: dict[str, EntityResolverFn] = {}
MAX_CONTEXT_REFS = 25
RESOLVER_TIMEOUT_SEC = 8.0


@dataclass(slots=True)
class ContextRefResolution:
    """Outcome of resolving a turn's context refs.

    ``unavailable`` entries carry ``{system, type, id, reason}`` and exist so the
    prompt can state what it could not load rather than omitting it silently.
    """

    entities: list[dict[str, Any]]
    unavailable: list[dict[str, str]]


def register_entity_resolver(system: str, resolver: EntityResolverFn) -> None:
    if not isinstance(system, str) or not system.strip():
        raise ValueError("entity resolver system must be a non-empty string")
    normalized = system.strip()
    if not inspect.iscoroutinefunction(resolver):
        raise TypeError(f"@entity_resolver({normalized!r}) must decorate an async function")
    existing = _resolvers.get(normalized)
    if existing is not None and existing is not resolver:
        raise ValueError(
            f"Duplicate @entity_resolver registration for system {normalized!r}: "
            f"{existing.__module__}.{existing.__qualname__} is already registered."
        )
    _resolvers[normalized] = resolver
    logger.debug(f"Registered entity resolver for system '{normalized}'")


def entity_resolver(system: str) -> Callable[[EntityResolverFn], EntityResolverFn]:
    """Decorator to register an entity resolver for a system.

    Usage:
        @entity_resolver("crm")
        async def resolve_crm_entities(refs: list[dict]) -> list[dict]:
            ...
    """

    def decorator(fn: EntityResolverFn) -> EntityResolverFn:
        register_entity_resolver(system, fn)
        return fn

    return decorator


UNRESOLVED_REF_REASON_KEY = "unresolved_reason"


def _unresolved_ref_identity(ref: dict[str, Any]) -> tuple[str, str, str, str]:
    metadata = ref.get("metadata")
    return (
        ref["ref_system"],
        ref["ref_type"],
        ref["ref_id"],
        json.dumps(metadata, sort_keys=True, separators=(",", ":"), default=str)
        if ref["ref_system"] == "dynamic" and isinstance(metadata, dict)
        else "",
    )


def build_unresolved_ref(ref: dict[str, Any]) -> dict[str, Any]:
    """A resolver's claim that its source failed for this exact reference.

    Distinct from leaving the ref unclaimed, which reports the entity as not found:
    a provider error must never read to the model as a deleted entity.
    """
    return {
        "ref_id": ref["ref_id"],
        UNRESOLVED_REF_REASON_KEY: "error",
        "_unresolved_ref_identity": _unresolved_ref_identity(ref),
    }


def _unavailable(ref: dict[str, Any], reason: str) -> dict[str, str]:
    return {
        "system": ref.get("ref_system", ""),
        "type": ref.get("ref_type", ""),
        "id": ref.get("ref_id", ""),
        "reason": reason,
    }


async def resolve_entities(refs: list[dict[str, Any]], *, db: Any) -> ContextRefResolution:
    """Group refs by system and run matching resolvers in parallel.

    Every ref is accounted for: one that cannot be resolved — because it was
    capped, its system has no resolver, the resolver failed, or the entity no
    longer exists — is reported in ``unavailable`` so the caller can tell the
    model what it is missing instead of silently answering with a hole.

    Resolvers claim a ref by putting its ``ref_id`` on the entity they return.
    """
    if not refs:
        return ContextRefResolution([], [])

    availability = await db.list_db_mention_type_availability()
    unavailable_ref_types = {
        (definition.ref_config["system"], definition.ref_config["type"])
        for definition in get_builtin_mention_definitions()
        if availability.get(definition.key) is False
    }

    by_system: dict[str, list[dict[str, Any]]] = {}
    unavailable: list[dict[str, str]] = []
    seen: set[tuple[str, ...]] = set()
    for ref in refs:
        if not isinstance(ref, dict):
            continue
        if len(seen) >= MAX_CONTEXT_REFS:
            unavailable.append(_unavailable(ref, "cap"))
            continue
        system = ref.get("ref_system", "")
        ref_type = ref.get("ref_type", "")
        ref_id = ref.get("ref_id", "")
        if not isinstance(system, str) or not system.strip():
            continue
        if not isinstance(ref_type, str) or not ref_type.strip():
            continue
        if not isinstance(ref_id, str) or not ref_id.strip():
            continue
        normalized_system = system.strip()
        if (normalized_system, ref_type.strip()) in unavailable_ref_types:
            unavailable.append(_unavailable(ref, "unavailable"))
            continue
        if normalized_system == "dynamic":
            # Dynamic mentions of the same id can still resolve to distinct
            # context when they carry different mention_type_id/metadata, so
            # those discriminators are part of the dedup identity.
            metadata = ref.get("metadata")
            metadata_key = (
                json.dumps(metadata, sort_keys=True, separators=(",", ":"), default=str)
                if isinstance(metadata, dict)
                else ""
            )
            key: tuple[str, ...] = (
                normalized_system,
                ref_type.strip(),
                ref_id.strip(),
                metadata_key,
            )
        else:
            key = (normalized_system, ref_type.strip(), ref_id.strip())
        if key in seen:
            continue
        seen.add(key)
        normalized_ref = dict(ref)
        normalized_ref.update(
            {
                "ref_system": normalized_system,
                "ref_type": ref_type.strip(),
                "ref_id": ref_id.strip(),
            }
        )
        by_system.setdefault(key[0], []).append(normalized_ref)

    tasks: list[tuple[str, Coroutine]] = []
    for system, system_refs in by_system.items():
        resolver = _resolvers.get(system)
        if resolver:
            tasks.append((system, asyncio.wait_for(resolver(system_refs), timeout=RESOLVER_TIMEOUT_SEC)))
        else:
            logger.warning(
                f"No entity resolver registered for system '{system}'",
                event="entity_resolver.unavailable",
                data={"system": system, "reason": "unsupported", "ref_count": len(system_refs)},
            )
            unavailable.extend(_unavailable(ref, "unsupported") for ref in system_refs)

    if not tasks:
        return ContextRefResolution([], unavailable)

    results = await asyncio.gather(*(t[1] for t in tasks), return_exceptions=True)

    entities: list[dict[str, Any]] = []
    for (system, _), result in zip(tasks, results, strict=True):
        system_refs = by_system[system]
        if isinstance(result, asyncio.TimeoutError):
            logger.warning(
                f"{system} entity resolver timed out after {RESOLVER_TIMEOUT_SEC:.1f}s",
                event="entity_resolver.unavailable",
                data={"system": system, "reason": "timeout", "ref_count": len(system_refs)},
            )
            unavailable.extend(_unavailable(ref, "timeout") for ref in system_refs)
            continue
        if isinstance(result, Exception):
            safe_error = redact_text(str(result))
            logger.warning(
                f"{system} entity resolver failed: {safe_error}",
                event="entity_resolver.unavailable",
                data={"system": system, "reason": "error", "ref_count": len(system_refs), "error": safe_error},
            )
            unavailable.extend(_unavailable(ref, "error") for ref in system_refs)
            continue
        if not isinstance(result, list):
            unavailable.extend(_unavailable(ref, "error") for ref in system_refs)
            continue
        failed = {
            entity["_unresolved_ref_identity"]
            for entity in result
            if isinstance(entity, dict) and UNRESOLVED_REF_REASON_KEY in entity
        }
        resolved = [
            entity for entity in result if not (isinstance(entity, dict) and UNRESOLVED_REF_REASON_KEY in entity)
        ]
        entities.extend(resolved)
        # A resolver claims a ref by echoing its ref_id. Anything unclaimed no
        # longer exists or is not visible, which the model needs to be told.
        claimed = {entity.get("ref_id") for entity in resolved if isinstance(entity, dict)}
        for ref in system_refs:
            if _unresolved_ref_identity(ref) in failed:
                unavailable.append(_unavailable(ref, "error"))
            elif ref["ref_id"] not in claimed:
                unavailable.append(_unavailable(ref, "not_found"))

    return ContextRefResolution(entities, unavailable)
