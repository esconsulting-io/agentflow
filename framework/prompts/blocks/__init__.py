"""
Prompt blocks for agent system prompts.

Contains modular prompt blocks that can be composed to create system prompts.
"""

from html import escape
from typing import Any

from framework.knowledge.knowledge_base import KnowledgeBase

# Capability blocks
from framework.prompts.blocks.capabilities.cached_results import CACHED_RESULTS
from framework.prompts.blocks.capabilities.capabilities_summary import CAPABILITIES
from framework.prompts.blocks.capabilities.citations import CITATIONS
from framework.prompts.blocks.capabilities.error_handling import ERROR_HANDLING
from framework.prompts.blocks.capabilities.mentions import MENTIONS
from framework.prompts.blocks.capabilities.salesforce_operations import SALESFORCE_OPERATIONS
from framework.prompts.blocks.capabilities.structured_output_enforcement import (
    STRUCTURED_OUTPUT_ENFORCEMENT,
    get_structured_output_enforcement,
)
from framework.prompts.blocks.capabilities.sub_agent_context import SUB_AGENT_CONTEXT
from framework.prompts.blocks.capabilities.tool_guidance import TOOL_GUIDANCE
from framework.prompts.blocks.capabilities.ui import (
    ARTIFACT_COMPANY_NEWS,
    ARTIFACT_DRAFT_ACCOUNT_SUMMARY,
    ARTIFACT_DRAFT_EMAIL,
    ARTIFACT_DRAFT_MEETING_INVITE,
    ARTIFACT_DRAFT_SCHEDULED_TASK,
    ARTIFACT_DRAFT_SLACK_MESSAGE,
    ARTIFACT_DRAFT_TASK,
    ARTIFACT_RECORDS_TABLE,
    ARTIFACT_SLACK_CHANNEL_HISTORY,
    ARTIFACT_SLACK_THREAD_HISTORY,
    UI,
    UI_CORE,
)
from framework.prompts.blocks.context.custom import get_custom_context

# Context blocks (dynamic)
from framework.prompts.blocks.context.datetime import get_datetime_context
from framework.prompts.blocks.context.examples import get_examples_context
from framework.prompts.blocks.context.salesforce import (
    get_salesforce_agent_context,
    get_salesforce_fiscal_quarters_context,
    get_salesforce_mappings_context,
    get_salesforce_rep_hierarchy_context,
    get_salesforce_user_summary_context,
)

# Core blocks
from framework.prompts.blocks.core import (
    ANSWER_FORMAT,
    COMMUNICATION,
    CONSTITUTION,
    INSTRUCTIONS,
    ROLE,
    SOUL,
)


# --- Inline dynamic block: knowledge_bases (kept tiny; avoid extra module file) ---
def _truncate_kb_desc(text: str, max_chars: int) -> str:
    s = (text or "").strip()
    if max_chars <= 0 or len(s) <= max_chars:
        return s
    return s[: max_chars - 1].rstrip() + "…"


def get_knowledge_bases_context(context: dict[str, Any] | None = None) -> str:
    """
    Render a compact catalog of available knowledge bases.

    Context keys (optional):
      - max_kbs: int (default 15)
      - max_desc_chars: int (default 180)
    """
    context = context or {}
    max_kbs = int(context.get("max_kbs") or 15)
    max_desc_chars = int(context.get("max_desc_chars") or 180)

    try:
        kbs = KnowledgeBase.list()
    except Exception:
        kbs = []

    if not kbs:
        return "No knowledge bases are currently registered."

    lines: list[str] = []
    for kb in kbs[: max(0, max_kbs)]:
        kb_id = getattr(kb, "id", None) or getattr(kb, "_id", None) or "unknown"
        name = getattr(kb, "name", None) or "Unnamed"
        desc = getattr(kb, "description", "") or ""
        desc = _truncate_kb_desc(str(desc), max_desc_chars)
        if desc:
            lines.append(f"- {name} (id: {kb_id}): {desc}")
        else:
            lines.append(f"- {name} (id: {kb_id})")

    remaining = len(kbs) - len(lines)
    if remaining > 0:
        lines.append(f"- (and {remaining} more)")

    lines.append("Use retrieval/search to query these knowledge bases by name or id.")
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
    "artifact_draft_email": ARTIFACT_DRAFT_EMAIL,
    "artifact_draft_meeting_invite": ARTIFACT_DRAFT_MEETING_INVITE,
    "artifact_draft_scheduled_task": ARTIFACT_DRAFT_SCHEDULED_TASK,
    "artifact_draft_task": ARTIFACT_DRAFT_TASK,
    "artifact_draft_slack_message": ARTIFACT_DRAFT_SLACK_MESSAGE,
    "artifact_slack_channel_history": ARTIFACT_SLACK_CHANNEL_HISTORY,
    "artifact_slack_thread_history": ARTIFACT_SLACK_THREAD_HISTORY,
    "artifact_draft_account_summary": ARTIFACT_DRAFT_ACCOUNT_SUMMARY,
    "artifact_records_table": ARTIFACT_RECORDS_TABLE,
    "artifact_company_news": ARTIFACT_COMPANY_NEWS,
    "salesforce_operations": SALESFORCE_OPERATIONS,
    "structured_output_enforcement": STRUCTURED_OUTPUT_ENFORCEMENT,
}

DYNAMIC_BLOCKS: dict[str, Any] = {
    "datetime": get_datetime_context,
    "examples": get_examples_context,
    "custom": get_custom_context,
    "knowledge_bases": get_knowledge_bases_context,
    "available_skills": get_available_skills_context,
    "salesforce_mappings": get_salesforce_mappings_context,
    "salesforce_user_summary": get_salesforce_user_summary_context,
    "salesforce_fiscal_quarters": get_salesforce_fiscal_quarters_context,
    "salesforce_rep_hierarchy": get_salesforce_rep_hierarchy_context,
    "salesforce_context": get_salesforce_agent_context,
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
    "knowledge_bases": "context",
    "available_skills": "context",
    "salesforce_mappings": "context",
    "salesforce_user_summary": "context",
    "salesforce_fiscal_quarters": "context",
    "salesforce_rep_hierarchy": "context",
    "salesforce_context": "context",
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
    "ARTIFACT_COMPANY_NEWS",
    "ARTIFACT_DRAFT_ACCOUNT_SUMMARY",
    "ARTIFACT_DRAFT_EMAIL",
    "ARTIFACT_DRAFT_MEETING_INVITE",
    "ARTIFACT_DRAFT_SCHEDULED_TASK",
    "ARTIFACT_DRAFT_SLACK_MESSAGE",
    "ARTIFACT_DRAFT_TASK",
    "ARTIFACT_RECORDS_TABLE",
    "ARTIFACT_SLACK_CHANNEL_HISTORY",
    "ARTIFACT_SLACK_THREAD_HISTORY",
    "SALESFORCE_OPERATIONS",
    "STRUCTURED_OUTPUT_ENFORCEMENT",
    "get_structured_output_enforcement",
    "get_datetime_context",
    "get_examples_context",
    "get_custom_context",
    "get_knowledge_bases_context",
    "get_available_skills_context",
    "build_available_skills_runtime_block",
    "get_salesforce_agent_context",
    "get_salesforce_mappings_context",
    "get_salesforce_user_summary_context",
    "get_salesforce_fiscal_quarters_context",
    "get_salesforce_rep_hierarchy_context",
]
