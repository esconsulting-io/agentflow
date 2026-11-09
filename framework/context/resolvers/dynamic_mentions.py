"""Dynamic mention resolver for tenant-configured mention types."""

from __future__ import annotations

import asyncio
from typing import Any

from framework.context.entity_resolvers import build_unresolved_ref, entity_resolver
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.mentions.catalog import get_mention_type
from framework.mentions.models import MentionDefinition
from framework.mentions.providers import MentionContext, hydrate_mention_context
from framework.security.redaction import redact_text

logger = get_logger()

DYNAMIC_MENTION_RESOLVER_MAX_CONCURRENCY = 10


def _exact_ref_string(value: Any) -> str:
    if isinstance(value, str) and value and value == value.strip():
        return value
    return ""


@entity_resolver("dynamic")
async def resolve_dynamic_mention_entities(refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    db = await get_database()
    sem = asyncio.Semaphore(DYNAMIC_MENTION_RESOLVER_MAX_CONCURRENCY)

    def _definition_key(ref: dict[str, Any]) -> str:
        metadata = ref.get("metadata")
        if isinstance(metadata, dict) and "mention_type_id" in metadata:
            return _exact_ref_string(metadata["mention_type_id"])
        return _exact_ref_string(ref.get("ref_type"))

    definitions: dict[str, MentionDefinition | None] = {}
    valid_refs = [ref for ref in refs if isinstance(ref, dict)]
    for definition_key in {_definition_key(ref) for ref in valid_refs}:
        if definition_key:
            definitions[definition_key] = await get_mention_type(db, definition_key)

    async def _resolve_one(ref: dict[str, Any]) -> MentionContext | None:
        definition_key = _definition_key(ref)
        if not definition_key:
            return None
        definition = definitions.get(definition_key)
        if definition is None or definition.is_system or not definition.is_enabled:
            return None
        ref_id = _exact_ref_string(ref.get("ref_id"))
        if not ref_id:
            return None
        async with sem:
            return await hydrate_mention_context(
                definition,
                ref_id=ref_id,
                ref=ref,
            )

    results = await asyncio.gather(*(_resolve_one(ref) for ref in valid_refs), return_exceptions=True)
    resolved: list[dict[str, Any]] = []
    for ref, result in zip(valid_refs, results, strict=True):
        if isinstance(result, dict):
            resolved.append(result)
        elif isinstance(result, Exception):
            # A provider failure is reported as such, never as a missing entity.
            safe_error = redact_text(str(result))
            logger.warning(
                f"Dynamic mention provider failed for {ref['ref_type']}: {safe_error}",
                event="mention_provider.hydrate_failed",
                data={"system": "dynamic", "mention_type": ref["ref_type"], "error": safe_error},
            )
            resolved.append(build_unresolved_ref(ref))
    return resolved
