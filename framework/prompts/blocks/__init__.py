"""
Prompt blocks for agent system prompts.

Contains modular prompt blocks that can be composed to create system prompts.
"""

from html import escape
from typing import Any

import sqlalchemy as sa

from framework.logging.enhanced_logger import get_logger

logger = get_logger()

# Capability blocks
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
from framework.prompts.blocks.context.custom import get_custom_context

# Context blocks (dynamic)
from framework.prompts.blocks.context.datetime import get_datetime_context
from framework.prompts.blocks.context.examples import get_examples_context

# Core blocks
from framework.prompts.blocks.core import (
    ANSWER_FORMAT,
    COMMUNICATION,
    CONSTITUTION,
    INSTRUCTIONS,
    ROLE,
    SOUL,
)


def _truncate_kb_desc(text: str, max_chars: int) -> str:
    s = (text or "").strip()
    if max_chars <= 0 or len(s) <= max_chars:
        return s
    return s[: max_chars - 1].rstrip() + "…"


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


async def build_available_skills_runtime_block(agent_name: str) -> str:
    """Async runtime builder wrapper for available_skills prompt block."""
    return get_available_skills_context({"agent_name": agent_name})


def _register_available_skills_prompt_block() -> None:
    """Register available_skills as a session-tier prompt block for all agents."""
    from framework.prompts.block_registry import PromptBlockRegistration, global_prompt_block_registry

    async def _build_available_skills(agent_name: str) -> str:
        return get_available_skills_context({"agent_name": agent_name})

    global_prompt_block_registry.register(
        PromptBlockRegistration(
            name="available_skills",
            tier="session",
            agents=[],
            builder=_build_available_skills,
            ttl=600,
            category="context",
        )
    )


_register_available_skills_prompt_block()


# Block dictionaries for easy lookup
BLOCKS: dict[str, str] = {
    "cached_results": CACHED_RESULTS,
    "soul": SOUL,
    "role": ROLE,
    "constitution": CONSTITUTION,
    "communication": COMMUNICATION,
    "instructions": INSTRUCTIONS,
    "answer_format": ANSWER_FORMAT,
    "capabilities": CAPABILITIES,
    "error_handling": ERROR_HANDLING,
    "sub_agent_context": SUB_AGENT_CONTEXT,
    "tool_guidance": TOOL_GUIDANCE,
    "ui": UI,
    "ui_core": UI_CORE,
    "citations": CITATIONS,
    "mentions": MENTIONS,
    "crm_operations": CRM_OPERATIONS,
    "structured_output_enforcement": STRUCTURED_OUTPUT_ENFORCEMENT,
}

DYNAMIC_BLOCKS: dict[str, Any] = {
    "datetime": get_datetime_context,
    "examples": get_examples_context,
    "custom": get_custom_context,
    "available_skills": get_available_skills_context,
}

# Block category definitions (single source of truth)
BLOCK_CATEGORIES: dict[str, str] = {
    "soul": "core",
    "role": "core",
    "constitution": "core",
    "communication": "core",
    "instructions": "core",
    "answer_format": "core",
    "sub_agent_context": "core",
    "cached_results": "capabilities",
    "ui_core": "capabilities",
    "citations": "capabilities",
    "mentions": "capabilities",
    "datetime": "context",
    "examples": "context",
    "custom": "context",
    "available_skills": "context",
}


def get_block_category(block_id: str) -> str:
    """Get the category for a block ID."""
    return BLOCK_CATEGORIES.get(block_id, "capabilities")


__all__ = [
    "BLOCKS",
    "DYNAMIC_BLOCKS",
    "BLOCK_CATEGORIES",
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
