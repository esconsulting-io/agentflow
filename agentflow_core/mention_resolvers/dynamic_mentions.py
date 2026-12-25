"""Dynamic mention resolver for tenant-configured mention types."""

from __future__ import annotations

from typing import Any

from agentflow_core.context.entity_resolvers import (
    EntityResolverResult,
    UnresolvedContextRef,
    build_unresolved_ref,
    entity_resolver,
)
from agentflow_core.database.connection import get_database
from agentflow_core.mentions.catalog import get_mention_type
from agentflow_core.mentions.models import MentionDefinition
from agentflow_core.mentions.providers import MentionContext, hydrate_mention_context
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.async_tasks import bounded_gather

logger = get_logger()

DYNAMIC_MENTION_RESOLVER_MAX_CONCURRENCY = 10


def _mention_type_key(ref: dict[str, Any]) -> str | None:
    """Return the ref's mention type id or key, or ``None`` when ``metadata.mention_type_id`` is malformed.

    ``metadata.mention_type_id`` routes the ref when present; otherwise ``ref_type`` names the type.
    """
    metadata = ref.get("metadata")
    if not isinstance(metadata, dict) or "mention_type_id" not in metadata:
        return ref["ref_type"]
    value = metadata["mention_type_id"]
    if isinstance(value, str) and value and value == value.strip():
        return value
    return None


@entity_resolver("dynamic")
async def resolve_dynamic_mention_entities(refs: list[dict[str, Any]]) -> EntityResolverResult:
    """Hydrate refs to tenant-configured mention types.

    A ref to an unavailable type is reported ``unavailable``; a ref to a system or unknown type resolves to nothing.
    """
    db = await get_database()

    definitions: dict[str, MentionDefinition | None] = {}
    for key in {_mention_type_key(ref) for ref in refs}:
        if key is not None:
            definitions[key] = await get_mention_type(db, key)

    async def _resolve_one(ref: dict[str, Any]) -> MentionContext | UnresolvedContextRef | None:
        key = _mention_type_key(ref)
        definition = None if key is None else definitions[key]
        if definition is None or definition.is_system:
            return None
        if not definition.available:
            return build_unresolved_ref(ref, reason="unavailable")
        return await hydrate_mention_context(definition, ref_id=ref["ref_id"], ref=ref)

    results = await bounded_gather(
        *(_resolve_one(ref) for ref in refs),
        max_concurrent=DYNAMIC_MENTION_RESOLVER_MAX_CONCURRENCY,
        return_exceptions=True,
    )
    resolved: list[dict[str, Any] | UnresolvedContextRef] = []
    for ref, result in zip(refs, results, strict=True):
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
                raise result
            # A provider failure is reported as such, never as a missing entity.
            safe_error = redact_text(str(result))
            logger.warning(
                f"Dynamic mention provider failed for {ref['ref_type']}: {safe_error}",
                event="mention_provider.hydrate_failed",
                data={"system": "dynamic", "mention_type": ref["ref_type"], "error": safe_error},
            )
            resolved.append(build_unresolved_ref(ref, reason="error"))
        elif isinstance(result, UnresolvedContextRef):
            resolved.append(result)
        elif result is not None:
            resolved.append(dict(result))
    return resolved
