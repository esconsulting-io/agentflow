"""Available mention types block — XML catalog of the workspace's registered mention types.

Sourced from the same mention registry ``get_mention_context`` resolves against
(builtin system/pack/extension definitions plus tenant-configured types, with
per-tenant availability), so the prompt catalog and runtime resolution cannot
diverge.
"""

from __future__ import annotations

from collections.abc import Sequence
from html import escape

from sqlalchemy.exc import SQLAlchemyError

from agentflow_core.database.connection import get_database
from agentflow_core.mentions.catalog import mention_types_from_rows, read_mention_type_rows
from agentflow_core.mentions.models import MentionDefinition
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.metrics import safe_increment
from agentflow_core.prompts.block_registry import prompt_block
from agentflow_core.prompts.errors import PromptBlockEmpty, SkipPromptBlockCache
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.prompt_read_budget import prompt_database_read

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
    db = await get_database()
    try:
        async with prompt_database_read(db), db.async_session_factory() as session:
            rows, availability = await read_mention_type_rows(db, session=session)
    except SQLAlchemyError as e:
        safe_increment("prompt_block.catalog_fetch_failed", tags=["resource:mention_type"])
        logger.warning(
            "Mention type catalog unavailable",
            event="prompt.available_mention_types_failed",
            data={"error_type": type(e).__name__, "message": redact_text(str(e))},
        )
        raise SkipPromptBlockCache("", reason="mention type storage unavailable") from e
    definitions = mention_types_from_rows(rows, availability, include_unavailable=False)
    if not definitions:
        raise PromptBlockEmpty()
    return _render_xml(definitions)
