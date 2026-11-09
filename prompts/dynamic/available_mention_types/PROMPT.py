"""Available mention types block — XML catalog of the workspace's registered mention types.

Sourced from the same mention registry ``get_mention_context`` resolves against
(builtin system/pack/extension definitions plus tenant-configured types, with
per-tenant availability), so the prompt catalog and runtime resolution cannot
diverge.
"""

from __future__ import annotations

from collections.abc import Sequence
from html import escape

from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.mentions.catalog import mention_types_from_rows, read_mention_type_rows
from framework.mentions.models import MentionDefinition
from framework.observability.metrics import safe_increment
from framework.prompts.block_registry import PromptBlockEmpty, SkipPromptBlockCache, prompt_block
from framework.utils.prompt_read_budget import prompt_database_read

logger = get_logger()

_INSTRUCTION = (
    "Closed catalog of mention types registered for this workspace. Emit only these types, "
    "plus any configured type a tool or runtime context supplies. Every mention requires the "
    "exact registered type key and an id and name from authoritative context."
)


def _render_xml(definitions: Sequence[MentionDefinition]) -> str:
    lines = ["<available_mention_types>", f"  <instructions>{escape(_INSTRUCTION)}</instructions>"]
    for definition in definitions:
        lines.append(
            f'  <type key="{escape(definition.key, quote=True)}" label="{escape(definition.label, quote=True)}" />'
        )
    lines.append("</available_mention_types>")
    return "\n".join(lines)


@prompt_block(
    name="available_mention_types",
    category="capabilities",
    configurable=True,
    cache_scope="tenant",
    supports_evaluation=True,
    agent_cache_scope="shared",
    description="XML catalog of the mention types registered for this workspace.",
)
async def render() -> str:
    try:
        db = await get_database()
        async with prompt_database_read(db), db.async_session_factory() as session:
            rows, availability = await read_mention_type_rows(db, session=session)
        definitions = mention_types_from_rows(rows, availability, include_unavailable=False)
    except Exception as e:  # noqa: BLE001 — block must render empty if the DB is partial/unavailable
        safe_increment("prompt_block.catalog_fetch_failed", tags=["resource:mention_type"])
        logger.debug(f"DB mention type fetch skipped: {e}")
        raise SkipPromptBlockCache("", reason="mention type catalog fetch failed") from e
    if not definitions:
        raise PromptBlockEmpty()
    return _render_xml(definitions)
