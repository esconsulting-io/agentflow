"""
Runtime-injected prompt helpers.

This module used to host every framework-shipped prompt block. Static content
now lives in ``prompts/<name>/PROMPT.md`` at the repo root and is registered
by ``framework.prompts.discovery.discover_prompts`` at startup. Dynamic
``@prompt_block`` async functions live in ``prompts/<name>/PROMPT.py`` and
are imported the same way.

What remains here:

* Sync renderers (``datetime``, ``examples``, ``custom``) — these are stateless
  Python functions called at prompt-build time, not always-on blocks, so they
  don't fit the filesystem-discovered pattern.
* The ``available_skills`` block — a hybrid with both an async builder and a
  sync renderer, wired manually because its rendering depends on the skill
  registry's state at call time.
* Helper functions imported by non-block callers (``get_knowledge_bases_context``
  is used by ``app/endpoints/emails.py``; ``get_examples_context`` by
  ``PromptBuilder.build``; ``get_structured_output_enforcement`` by
  tool-invocation paths).
"""

from html import escape
from typing import Any

import sqlalchemy as sa

from framework.logging.enhanced_logger import get_logger
from framework.prompts.block_registry import PromptBlockRegistration, global_prompt_block_registry
from framework.prompts.blocks.capabilities.structured_output_enforcement import (  # noqa: F401
    STRUCTURED_OUTPUT_ENFORCEMENT,
    get_structured_output_enforcement,
)
from framework.prompts.blocks.context.custom import get_custom_context
from framework.prompts.blocks.context.datetime import get_datetime_context
from framework.prompts.blocks.context.examples import get_examples_context
from framework.prompts.utils import truncate_text

logger = get_logger()

# ============================================================================
# Sync renderers — called on demand by PromptBuilder, not auto-included.
# ============================================================================
global_prompt_block_registry._register_sync_block(
    "datetime",
    get_datetime_context,
    category="context",
    description="Current date, time, and timezone (UTC + user-local) — rebuilt every turn",
)
global_prompt_block_registry._register_sync_block(
    "examples",
    get_examples_context,
    category="context",
    description="Example input/output pairs for few-shot prompting",
)
global_prompt_block_registry._register_sync_block(
    "custom",
    get_custom_context,
    category="context",
    description="Arbitrary additional context injected from agent configuration",
)


# ============================================================================
# Helpers used by other modules (not themselves blocks)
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


# ============================================================================
# Hybrid block: async builder + sync renderer, both valid at different times.
# ============================================================================
global_prompt_block_registry._register(
    PromptBlockRegistration(
        name="available_skills",
        description="Catalog of skills the agent can invoke, rendered as XML metadata",
        tier="session",
        agents=[],
        builder=_build_available_skills_runtime,
        sync_renderer=get_available_skills_context,
        ttl=600,
        category="context",
        configurable=True,
    )
)


def get_block_category(block_id: str) -> str:
    """Get the category for a block ID. Delegates to the registry."""
    return global_prompt_block_registry.get_block_category(block_id)


# ============================================================================
# Trigger filesystem discovery of prompts/<name>/PROMPT.md and PROMPT.py.
# Runs last so any block name that clashes with the manually-wired ones above
# (``datetime``, ``examples``, ``custom``, ``available_skills``) wins — the
# filesystem file takes precedence via register-replace semantics.
# ============================================================================
from framework.content_paths import customer_prompt_roots  # noqa: E402
from framework.prompts.discovery import default_prompt_root, discover_prompts  # noqa: E402

for _root in [default_prompt_root(), *customer_prompt_roots()]:
    _discovery = discover_prompts(_root)
    if _discovery.errors:
        for _path, _err in _discovery.errors.items():
            logger.warning(f"Prompt discovery error at {_path}: {_err}")

# Artifact teaching prompts are a subset of the prompt-block registry — each
# artifact declares a prompt block via @artifact. Trigger artifact discovery
# here so a caller who imports framework.prompts gets the complete picture
# (base prompt blocks + every artifact_<type> teaching block) in one shot.
import framework.artifacts  # noqa: E402, F401 — side-effect discovery

__all__ = [
    "get_block_category",
    "STRUCTURED_OUTPUT_ENFORCEMENT",
    "get_structured_output_enforcement",
    "get_datetime_context",
    "get_examples_context",
    "get_custom_context",
    "get_knowledge_bases_context",
    "get_available_skills_context",
]
