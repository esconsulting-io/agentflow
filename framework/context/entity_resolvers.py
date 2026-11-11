"""Entity resolver registry and context-ref resolution.

Each resolver handles one ``ref_system`` (for example ``"knowledge_base"`` or an extension's ``"crm"``) and
returns entity context dicts for injection into the user turn via ``build_llm_input_with_context_tags``. A resolver
returns ``build_unresolved_ref(ref, reason=...)`` for a ref it recognises but cannot load (its source failed, or
the ref's type is unavailable in this workspace), so the ref is not reported as a missing entity.

Usage:
    from framework.context.entity_resolvers import entity_resolver

    @entity_resolver("crm")
    async def resolve_crm_entities(refs: list[dict]) -> list[dict]:
        ...
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import dataclass
import inspect
import json
from typing import Any, Literal

from framework.logging.enhanced_logger import get_logger
from framework.mentions.defaults import get_builtin_mention_definitions
from framework.security.redaction import redact_text

logger = get_logger()

MAX_CONTEXT_REFS = 25
RESOLVER_TIMEOUT_SEC = 8.0

ContextRefIdentity = tuple[str, str, str, str]
UnresolvedContextRefReason = Literal["error", "unavailable"]


@dataclass(frozen=True, slots=True)
class UnresolvedContextRef:
    """A resolver's claim that it could not load the ref with this identity, and why.

    ``error``: the ref's source failed. ``unavailable``: the ref's type exists but is not available in this
    workspace. Distinct from leaving the ref unclaimed, which reports the entity as not found: neither case may read
    to the model as a deleted entity.
    """

    identity: ContextRefIdentity
    reason: UnresolvedContextRefReason


EntityResolverResult = Sequence[dict[str, Any] | UnresolvedContextRef]
EntityResolverFn = Callable[[list[dict[str, Any]]], Coroutine[Any, Any, EntityResolverResult]]

_resolvers: dict[str, EntityResolverFn] = {}


@dataclass(frozen=True, slots=True)
class ContextRefResolution:
    """Outcome of resolving a turn's context refs.

    ``unavailable`` entries carry ``{system, type, id, reason}`` and exist so the
    prompt can state what it could not load rather than omitting it silently.
    """

    entities: list[dict[str, Any]]
    unavailable: list[dict[str, str]]


def register_entity_resolver(system: str, resolver: EntityResolverFn) -> None:
    """Register ``resolver`` for refs whose ``ref_system`` is exactly ``system``."""
    if not isinstance(system, str) or not system or system != system.strip():
        raise ValueError("entity resolver system must be a non-empty string without surrounding whitespace")
    if not inspect.iscoroutinefunction(resolver):
        raise TypeError(f"@entity_resolver({system!r}) must decorate an async function")
    existing = _resolvers.get(system)
    if existing is not None and existing is not resolver:
        raise ValueError(
            f"Duplicate @entity_resolver registration for system {system!r}: "
            f"{existing.__module__}.{existing.__qualname__} is already registered."
        )
    _resolvers[system] = resolver
    logger.debug(f"Registered entity resolver for system '{system}'")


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


def _context_ref_identity(ref: dict[str, Any]) -> ContextRefIdentity:
    """Identify a ref for de-duplication and failure claims.

    Dynamic mentions of the same id can resolve to distinct context when they carry different
    ``mention_type_id``/metadata, so for the ``dynamic`` system the metadata is part of the identity.
    """
    metadata = ref.get("metadata")
    return (
        ref["ref_system"],
        ref["ref_type"],
        ref["ref_id"],
        json.dumps(metadata, sort_keys=True, separators=(",", ":"), default=str)
        if ref["ref_system"] == "dynamic" and isinstance(metadata, dict)
        else "",
    )


def build_unresolved_ref(ref: dict[str, Any], *, reason: UnresolvedContextRefReason) -> UnresolvedContextRef:
    """Build a resolver's claim that it could not load exactly this ref, for ``reason``."""
    return UnresolvedContextRef(_context_ref_identity(ref), reason)


def _unavailable(ref: dict[str, Any], reason: str) -> dict[str, str]:
    return {"system": ref["ref_system"], "type": ref["ref_type"], "id": ref["ref_id"], "reason": reason}


async def resolve_entities(refs: list[dict[str, Any]], *, db: Any) -> ContextRefResolution:
    """Group refs by system and run matching resolvers in parallel.

    ``refs`` are validated context refs: ``ref_system``, ``ref_type`` and ``ref_id`` are exact non-empty strings.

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
    seen: set[ContextRefIdentity] = set()
    for ref in refs:
        if len(seen) >= MAX_CONTEXT_REFS:
            unavailable.append(_unavailable(ref, "cap"))
            continue
        if (ref["ref_system"], ref["ref_type"]) in unavailable_ref_types:
            unavailable.append(_unavailable(ref, "unavailable"))
            continue
        identity = _context_ref_identity(ref)
        if identity in seen:
            continue
        seen.add(identity)
        by_system.setdefault(ref["ref_system"], []).append(ref)

    tasks: dict[str, Coroutine[Any, Any, EntityResolverResult]] = {}
    for system, system_refs in by_system.items():
        resolver = _resolvers.get(system)
        if resolver is None:
            logger.warning(
                f"No entity resolver registered for system '{system}'",
                event="entity_resolver.unavailable",
                data={"system": system, "reason": "unsupported", "ref_count": len(system_refs)},
            )
            unavailable.extend(_unavailable(ref, "unsupported") for ref in system_refs)
        else:
            tasks[system] = asyncio.wait_for(resolver(system_refs), timeout=RESOLVER_TIMEOUT_SEC)

    results = await asyncio.gather(*tasks.values(), return_exceptions=True)

    entities: list[dict[str, Any]] = []
    for system, result in zip(tasks, results, strict=True):
        system_refs = by_system[system]
        if isinstance(result, TimeoutError):
            logger.warning(
                f"{system} entity resolver timed out after {RESOLVER_TIMEOUT_SEC:.1f}s",
                event="entity_resolver.unavailable",
                data={"system": system, "reason": "timeout", "ref_count": len(system_refs)},
            )
            unavailable.extend(_unavailable(ref, "timeout") for ref in system_refs)
            continue
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
                raise result
            safe_error = redact_text(str(result))
            logger.warning(
                f"{system} entity resolver failed: {safe_error}",
                event="entity_resolver.unavailable",
                data={"system": system, "reason": "error", "ref_count": len(system_refs), "error": safe_error},
            )
            unavailable.extend(_unavailable(ref, "error") for ref in system_refs)
            continue
        failed = {item.identity: item.reason for item in result if isinstance(item, UnresolvedContextRef)}
        resolved = [item for item in result if not isinstance(item, UnresolvedContextRef)]
        entities.extend(resolved)
        # A resolver claims a ref by echoing its ref_id. Anything unclaimed no
        # longer exists or is not visible, which the model needs to be told.
        claimed = {entity.get("ref_id") for entity in resolved}
        for ref in system_refs:
            identity = _context_ref_identity(ref)
            if identity in failed:
                unavailable.append(_unavailable(ref, failed[identity]))
            elif ref["ref_id"] not in claimed:
                unavailable.append(_unavailable(ref, "not_found"))

    return ContextRefResolution(entities, unavailable)
