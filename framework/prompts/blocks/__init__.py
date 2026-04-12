"""
Prompt blocks for agent system prompts.

All blocks self-register in the global PromptBlockRegistry when their module
is imported. This file imports all block modules to trigger registration.

Block types:
  - Static blocks (core.py, capabilities/*.py): use static_block() to register
  - Sync dynamic blocks (context/*.py): registered here via register_sync_block()
  - Async runtime blocks (framework/context/blocks/*.py): use @prompt_block decorator
"""

from html import escape
from typing import Any

import sqlalchemy as sa

from framework.logging.enhanced_logger import get_logger
from framework.prompts.block_registry import PromptBlockRegistration, global_prompt_block_registry
from framework.prompts.utils import truncate_text

logger = get_logger()

# ============================================================================
# Import block modules to trigger self-registration via static_block()
# ============================================================================

# Core blocks
# Capability blocks
from framework.prompts.blocks.capabilities.cached_results import CACHED_RESULTS  # noqa: F401
from framework.prompts.blocks.capabilities.capabilities_summary import CAPABILITIES  # noqa: F401
from framework.prompts.blocks.capabilities.citations import CITATIONS  # noqa: F401
from framework.prompts.blocks.capabilities.crm_operations import CRM_OPERATIONS  # noqa: F401
from framework.prompts.blocks.capabilities.error_handling import ERROR_HANDLING  # noqa: F401
from framework.prompts.blocks.capabilities.mentions import MENTIONS  # noqa: F401
from framework.prompts.blocks.capabilities.structured_output_enforcement import (  # noqa: F401
    STRUCTURED_OUTPUT_ENFORCEMENT,
    get_structured_output_enforcement,
)
from framework.prompts.blocks.capabilities.sub_agent_context import SUB_AGENT_CONTEXT  # noqa: F401
from framework.prompts.blocks.capabilities.tool_guidance import TOOL_GUIDANCE  # noqa: F401
from framework.prompts.blocks.capabilities.ui import UI_CORE  # noqa: F401

# ============================================================================
# Sync dynamic blocks (registered here — these are functions, not strings)
# ============================================================================
from framework.prompts.blocks.context.custom import get_custom_context
from framework.prompts.blocks.context.datetime import get_datetime_context
from framework.prompts.blocks.context.examples import get_examples_context
from framework.prompts.blocks.core import (  # noqa: F401
    ANSWER_FORMAT,
    COMMUNICATION,
    CONSTITUTION,
    INSTRUCTIONS,
    ROLE,
    SOUL,
)

global_prompt_block_registry.register_sync_block(
    "datetime",
    get_datetime_context,
    category="context",
    description="Current date, time, and timezone (UTC + user-local) — rebuilt every turn",
)
global_prompt_block_registry.register_sync_block(
    "examples",
    get_examples_context,
    category="context",
    description="Example input/output pairs for few-shot prompting",
)
global_prompt_block_registry.register_sync_block(
    "custom",
    get_custom_context,
    category="context",
    description="Arbitrary additional context injected from agent configuration",
)


# ============================================================================
# Async runtime blocks with sync fallback
# ============================================================================


async def get_knowledge_bases_context(
    max_kbs: int = 15,
    max_desc_chars: int = 180,
) -> str:
    """Render a compact catalog of knowledge bases the current agent can search."""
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
        desc = truncate_text(str(row.description or "").strip(), max_desc_chars, suffix="\u2026")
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


async def _build_available_skills_runtime(agent_name: str) -> str:
    return get_available_skills_context({"agent_name": agent_name})


global_prompt_block_registry.register(
    PromptBlockRegistration(
        name="available_skills",
        description="Catalog of skills the agent can invoke, rendered as XML metadata",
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
