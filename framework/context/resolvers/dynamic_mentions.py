"""Dynamic mention resolver for tenant-configured mention types."""

from __future__ import annotations

import asyncio
from typing import Any

from framework.context.entity_resolvers import entity_resolver
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.mentions.catalog import get_mention_type
from framework.mentions.models import MentionDefinition
from framework.mentions.providers import MentionProviderError, hydrate_mention_context

logger = get_logger()

DYNAMIC_MENTION_RESOLVER_MAX_CONCURRENCY = 10


@entity_resolver("dynamic")
async def resolve_dynamic_mention_entities(refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    db = await get_database()
    sem = asyncio.Semaphore(DYNAMIC_MENTION_RESOLVER_MAX_CONCURRENCY)

    def _definition_key(ref: dict[str, Any]) -> str:
        metadata = ref.get("metadata")
        mention_type_id = str(metadata.get("mention_type_id") or "").strip() if isinstance(metadata, dict) else ""
        ref_type = str(ref.get("ref_type") or "").strip()
        return mention_type_id or ref_type

    definitions: dict[str, MentionDefinition | None] = {}
    for definition_key in {_definition_key(ref) for ref in refs if isinstance(ref, dict)}:
        if definition_key:
            definitions[definition_key] = await get_mention_type(db, definition_key)

    async def _resolve_one(ref: dict[str, Any]) -> dict[str, Any] | None:
        definition_key = _definition_key(ref)
        if not definition_key:
            return None
        definition = definitions.get(definition_key)
        if definition is None or definition.is_system or not definition.is_enabled:
            return None
        ref_id = str(ref.get("ref_id") or "").strip()
        if not ref_id:
            return None
        try:
            async with sem:
                return await hydrate_mention_context(
                    definition,
                    ref_id=ref_id,
                    ref_name=str(ref.get("label") or "").strip(),
                    ref=ref,
                )
        except MentionProviderError as exc:
            logger.warning(f"Dynamic mention provider failed for {definition.key}: {exc}")
            return None

    results = await asyncio.gather(*(_resolve_one(ref) for ref in refs), return_exceptions=True)
    resolved: list[dict[str, Any]] = []
    for result in results:
        if isinstance(result, dict):
            resolved.append(result)
        elif isinstance(result, Exception):
            logger.warning(f"Dynamic mention resolver failed (non-fatal): {result}")
    return resolved
