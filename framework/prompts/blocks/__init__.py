"""
Prompt blocks for agent system prompts.

All blocks are registered in the global_prompt_block_registry as the single
source of truth. Static blocks, sync dynamic blocks, and async runtime blocks
all go through one registry.
"""

from html import escape
from typing import Any

import sqlalchemy as sa

from framework.logging.enhanced_logger import get_logger
from framework.prompts.block_registry import PromptBlockRegistration, global_prompt_block_registry

logger = get_logger()

# ============================================================================
# Capability blocks (static strings)
# ============================================================================
from framework.prompts.blocks.capabilities.cached_results import CACHED_RESULTS
from framework.prompts.blocks.capabilities.capabilities_summary import CAPABILITIES
from framework.prompts.blocks.capabilities.citations import CITATIONS
from framework.prompts.blocks.capabilities.crm_operations import CRM_OPERATIONS
from framework.prompts.blocks.capabilities.error_handling import ERROR_HANDLING
from framework.prompts.blocks.capabilities.mentions import MENTIONS
from framework.prompts.blocks.capabilities.structured_output_enforcement import (
    STRUCTURED_OUTPUT_ENFORCEMENT,
    get_structured_output_enforcement,
)
from framework.prompts.blocks.capabilities.sub_agent_context import SUB_AGENT_CONTEXT
from framework.prompts.blocks.capabilities.tool_guidance import TOOL_GUIDANCE
from framework.prompts.blocks.capabilities.ui import (
    UI,
    UI_CORE,
)

# Context blocks (sync dynamic)
from framework.prompts.blocks.context.custom import get_custom_context
from framework.prompts.blocks.context.datetime import get_datetime_context
from framework.prompts.blocks.context.examples import get_examples_context

# Core blocks (static strings)
from framework.prompts.blocks.core import (
    ANSWER_FORMAT,
    COMMUNICATION,
    CONSTITUTION,
    INSTRUCTIONS,
    ROLE,
    SOUL,
)

# ============================================================================
# Register ALL static blocks in the global registry
# ============================================================================
_STATIC_BLOCKS: dict[str, tuple[str, str]] = {
    # (content, category)
    "soul": (SOUL, "core"),
    "role": (ROLE, "core"),
    "constitution": (CONSTITUTION, "core"),
    "communication": (COMMUNICATION, "core"),
    "instructions": (INSTRUCTIONS, "core"),
    "answer_format": (ANSWER_FORMAT, "core"),
    "sub_agent_context": (SUB_AGENT_CONTEXT, "core"),
    "cached_results": (CACHED_RESULTS, "capabilities"),
    "capabilities": (CAPABILITIES, "capabilities"),
    "error_handling": (ERROR_HANDLING, "capabilities"),
    "tool_guidance": (TOOL_GUIDANCE, "capabilities"),
    "ui": (UI, "capabilities"),
    "ui_core": (UI_CORE, "capabilities"),
    "citations": (CITATIONS, "capabilities"),
    "mentions": (MENTIONS, "capabilities"),
    "crm_operations": (CRM_OPERATIONS, "capabilities"),
    "structured_output_enforcement": (STRUCTURED_OUTPUT_ENFORCEMENT, "capabilities"),
}

for _name, (_content, _category) in _STATIC_BLOCKS.items():
    global_prompt_block_registry.register_static_block(_name, _content, category=_category)

# ============================================================================
# Register sync dynamic blocks
# ============================================================================
global_prompt_block_registry.register_sync_block(
    "datetime",
    get_datetime_context,
    category="context",
)
global_prompt_block_registry.register_sync_block(
    "examples",
    get_examples_context,
    category="context",
)
global_prompt_block_registry.register_sync_block(
    "custom",
    get_custom_context,
    category="context",
)


# ============================================================================
# Async runtime blocks (registered via @prompt_block in their own modules)
# ============================================================================


def _truncate_kb_desc(text: str, max_chars: int) -> str:
    s = (text or "").strip()
    if max_chars <= 0 or len(s) <= max_chars:
        return s
    return s[: max_chars - 1].rstrip() + "\u2026"


async def get_knowledge_bases_context(
    max_kbs: int = 15,
    max_desc_chars: int = 180,
) -> str:
    """
    Render a compact catalog of knowledge bases the current agent can search.

    Scoped by agent_kbs when an agent_id is set in context, so the prompt
    only advertises KBs the retrieval tool can actually access.
    """
    from sqlalchemy import text as sa_text

    from framework.context.tool_context import get_agent_id
    from framework.database.connection import get_database

    try:
        db = await get_database()
        agent_id = get_agent_id()

        async with db.async_session_factory() as session:
            if agent_id:
                result = await session.execute(
                    sa_text(
                        "SELECT kb.id::text, kb.name, kb.description "
                        "FROM knowledge_bases kb "
                        "JOIN agent_kbs ak ON kb.id = ak.kb_id "
                        "WHERE ak.agent_id = :agent_id AND ak.is_active = true AND kb.is_active = true "
                        "ORDER BY kb.name LIMIT :lim"
                    ),
                    {"agent_id": agent_id, "lim": max_kbs + 1},
                )
            else:
                from framework.database.migration_models import KnowledgeBaseModel

                result = await session.execute(
                    sa.select(
                        KnowledgeBaseModel.id,
                        KnowledgeBaseModel.name,
                        KnowledgeBaseModel.description,
                    )
                    .where(KnowledgeBaseModel.is_active)
                    .order_by(KnowledgeBaseModel.name)
                    .limit(max_kbs + 1)
                )
            rows = result.all()
    except (ValueError, TypeError, RuntimeError) as e:
        logger.debug(f"Could not load KB context: {e}")
        return ""

    if not rows:
        return "No knowledge bases are currently available."

    lines: list[str] = []
    for row in rows[:max_kbs]:
        desc = _truncate_kb_desc(str(row.description or ""), max_desc_chars)
        if desc:
            lines.append(f"- {row.name} (id: {row.id}): {desc}")
        else:
            lines.append(f"- {row.name} (id: {row.id})")

    if len(rows) > max_kbs:
        lines.append("- (and more...)")

    lines.append(
        "When searching, pass relevant KB IDs to the retrieval tool's"
        " knowledge_bases parameter rather than searching all."
    )
    return "\n".join(lines).strip()


def get_available_skills_context(context: dict[str, Any] | None = None) -> str:
    """Render discovered skills as XML metadata for low-cost prompt injection."""
    from framework.skills import global_skill_registry

    agent_name = (context or {}).get("agent_name")
    catalog = global_skill_registry.get_catalog(agent_name=agent_name)
    if not catalog:
        return ""

    lines = ["<available_skills>"]
    for skill in catalog:
        lines.append("  <skill>")
        lines.append(f"    <name>{escape(skill.name)}</name>")
        lines.append(f"    <description>{escape(skill.description)}</description>")
        lines.append("  </skill>")
    lines.append("</available_skills>")
    return "\n".join(lines)


# Register available_skills with both async builder (for runtime context)
# and sync renderer (for PromptBuilder preview) in a single registration.


async def _build_available_skills_runtime(agent_name: str) -> str:
    return get_available_skills_context({"agent_name": agent_name})


global_prompt_block_registry.register(
    PromptBlockRegistration(
        name="available_skills",
        tier="session",
        agents=[],
        builder=_build_available_skills_runtime,
        sync_renderer=get_available_skills_context,
        needs_agent_name=True,
        ttl=600,
        category="context",
        configurable=True,
    )
)


def get_block_category(block_id: str) -> str:
    """Get the category for a block ID. Delegates to the registry."""
    return global_prompt_block_registry.get_block_category(block_id)


__all__ = [
    "get_block_category",
    "SOUL",
    "ROLE",
    "CONSTITUTION",
    "COMMUNICATION",
    "INSTRUCTIONS",
    "ANSWER_FORMAT",
    "CACHED_RESULTS",
    "CAPABILITIES",
    "ERROR_HANDLING",
    "SUB_AGENT_CONTEXT",
    "TOOL_GUIDANCE",
    "UI",
    "UI_CORE",
    "CITATIONS",
    "MENTIONS",
    "CRM_OPERATIONS",
    "STRUCTURED_OUTPUT_ENFORCEMENT",
    "get_structured_output_enforcement",
    "get_datetime_context",
    "get_examples_context",
    "get_custom_context",
    "get_knowledge_bases_context",
    "get_available_skills_context",
]
