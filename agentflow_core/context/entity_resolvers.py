"""Entity resolver registry and context-ref resolution.

Each resolver handles one ``ref_system`` (for example ``"knowledge_base"`` or an extension's ``"crm"``) and
returns entity context dicts, which ``resolve_entities`` reads into ``ResolvedMention`` records for
``build_llm_input_with_context_tags``. A resolver returns ``build_unresolved_ref(ref, reason=...)`` for a ref it
recognises but cannot load (its source failed, or the ref's type is unavailable in this workspace), so the ref is not
reported as a missing entity.

Usage:
    from framework.extensions.api.mentions import entity_resolver

    @entity_resolver("crm")
    async def resolve_crm_entities(refs: list[dict]) -> list[dict]:
        ...
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
import inspect
import json
from typing import Any, Literal, TypeVar

from agentflow_core.mentions.defaults import get_builtin_mention_definitions
from agentflow_core.mentions.store import MentionTypeStore
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import exception_log_data, redact_text
from agentflow_core.utils.async_tasks import bounded_gather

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


@dataclass(frozen=True, slots=True)
class ResolvedMention:
    """One resolved context ref as the user turn renders it.

    ``ref_id`` is the requested ref this entity claims; ``id`` is the entity's canonical id.
    """

    system: str
    type: str
    ref_id: str
    id: str
    name: str
    content: str

    @classmethod
    def from_resolver_entity(cls, entity: Mapping[str, Any]) -> ResolvedMention:
        """Read the exact fields a resolver returns; extra resolver keys are ignored."""
        values = {}
        for field_name in ("system", "type", "ref_id", "id", "name", "content"):
            value = entity[field_name]
            if not isinstance(value, str):
                raise ValueError(f"resolved entity field {field_name!r} must be a string")
            values[field_name] = value
        return cls(**values)


UnavailableReason = Literal["cap", "unavailable", "unsupported", "timeout", "error", "not_found", "budget"]


@dataclass(frozen=True, slots=True)
class UnavailableContextRef:
    """A context ref the turn could not load or fit, reported to the model by identity."""

    system: str
    type: str
    id: str
    reason: UnavailableReason

    @classmethod
    def for_ref(cls, ref: Mapping[str, Any], reason: UnavailableReason) -> UnavailableContextRef:
        return cls(system=ref["ref_system"], type=ref["ref_type"], id=ref["ref_id"], reason=reason)


EntityResolverResult = Sequence[dict[str, Any] | UnresolvedContextRef]
EntityResolverFn = Callable[[list[dict[str, Any]]], Coroutine[Any, Any, EntityResolverResult]]
_ResolverFn = TypeVar("_ResolverFn", bound=EntityResolverFn)

# allow[ASYNC-3/module-global-state:import-time-registry]: filled by @entity_resolver while resolver modules import
_resolvers: dict[str, EntityResolverFn] = {}


@dataclass(frozen=True, slots=True)
class ContextRefResolution:
    """Outcome of resolving a turn's context refs.

    ``unavailable`` exists so the prompt can state what it could not load rather than omitting it silently.
    """

    entities: list[ResolvedMention]
    unavailable: list[UnavailableContextRef]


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


@contextmanager
def entity_resolvers_for_testing(resolvers: Mapping[str, EntityResolverFn]) -> Iterator[None]:
    """Resolve refs with exactly ``resolvers`` inside the block, then restore the registered resolvers."""
    registered = dict(_resolvers)
    _resolvers.clear()
    _resolvers.update(resolvers)
    try:
        yield
    finally:
        _resolvers.clear()
        _resolvers.update(registered)


def entity_resolver(system: str) -> Callable[[_ResolverFn], _ResolverFn]:
    """Decorator to register an entity resolver for a system.

    Usage:
        @entity_resolver("crm")
        async def resolve_crm_entities(refs: list[dict]) -> list[dict]:
            ...
    """

    def decorator(fn: _ResolverFn) -> _ResolverFn:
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

    availability = await MentionTypeStore(db).list_db_mention_type_availability()
    unavailable_ref_types = {
        (definition.ref_config["system"], definition.ref_config["type"])
        for definition in get_builtin_mention_definitions()
        if availability.get(definition.key) is False
    }

    by_system: dict[str, list[dict[str, Any]]] = {}
    unavailable: list[UnavailableContextRef] = []
    seen: set[ContextRefIdentity] = set()
    for ref in refs:
        if len(seen) >= MAX_CONTEXT_REFS:
            unavailable.append(UnavailableContextRef.for_ref(ref, "cap"))
            continue
        if (ref["ref_system"], ref["ref_type"]) in unavailable_ref_types:
            unavailable.append(UnavailableContextRef.for_ref(ref, "unavailable"))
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
            unavailable.extend(UnavailableContextRef.for_ref(ref, "unsupported") for ref in system_refs)
        else:
            tasks[system] = asyncio.wait_for(resolver(system_refs), timeout=RESOLVER_TIMEOUT_SEC)

    results = await bounded_gather(*tasks.values(), return_exceptions=True)

    entities: list[ResolvedMention] = []
    for system, result in zip(tasks, results, strict=True):
        system_refs = by_system[system]
        if isinstance(result, TimeoutError):
            logger.warning(
                f"{system} entity resolver timed out after {RESOLVER_TIMEOUT_SEC:.1f}s",
                event="entity_resolver.unavailable",
                data={"system": system, "reason": "timeout", "ref_count": len(system_refs)},
            )
            unavailable.extend(UnavailableContextRef.for_ref(ref, "timeout") for ref in system_refs)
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
            unavailable.extend(UnavailableContextRef.for_ref(ref, "error") for ref in system_refs)
            continue
        failed: dict[ContextRefIdentity, UnresolvedContextRefReason] = {
            item.identity: item.reason for item in result if isinstance(item, UnresolvedContextRef)
        }
        try:
            resolved = [
                ResolvedMention.from_resolver_entity(item)
                for item in result
                if not isinstance(item, UnresolvedContextRef)
            ]
        except (KeyError, ValueError) as exc:
            logger.warning(
                "Entity resolver returned a malformed entity",
                event="entity_resolver.unavailable",
                data={
                    "system": system,
                    "reason": "malformed",
                    "ref_count": len(system_refs),
                    **exception_log_data(exc),
                },
            )
            unavailable.extend(UnavailableContextRef.for_ref(ref, "error") for ref in system_refs)
            continue
        entities.extend(resolved)
        # A resolver claims a ref by echoing its ref_id. Anything unclaimed no
        # longer exists or is not visible, which the model needs to be told.
        claimed = {entity.ref_id for entity in resolved}
        for ref in system_refs:
            identity = _context_ref_identity(ref)
            if identity in failed:
                unavailable.append(UnavailableContextRef.for_ref(ref, failed[identity]))
            elif ref["ref_id"] not in claimed:
                unavailable.append(UnavailableContextRef.for_ref(ref, "not_found"))

    return ContextRefResolution(entities, unavailable)
