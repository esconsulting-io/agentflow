"""Async prompt-block catalog projection shared by API endpoints and services.

The catalog for an agent is the set of prompt blocks that target it, projected
with tenant DB overrides applied. Both the prompt-configuration endpoints and
atomic sub-agent creation need this exact projection, so it lives here as the
single source of truth rather than being reimplemented per call site.
"""

from __future__ import annotations

from typing import Any

from framework.prompts.catalog import PromptBlockCatalogItem, build_agent_prompt_block_catalog
from framework.prompts.db_blocks import load_db_prompt_blocks


async def build_agent_prompt_catalog(
    agent_name: str,
    *,
    owner_agent_id: str | None,
    role: Any = None,
    rows: list[dict[str, Any]] | None = None,
) -> list[PromptBlockCatalogItem]:
    """Build the canonical Prompt Builder catalog for one agent.

    ``owner_agent_id`` scopes agent-owned block shadows; ``None`` projects a
    prospective agent that owns no blocks yet. ``rows`` lets callers supply an
    already-loaded (or projected/draft) row set instead of reading from the DB.
    """
    if rows is None:
        rows = await load_db_prompt_blocks(None, include_disabled=True)
    return build_agent_prompt_block_catalog(
        agent_name=agent_name,
        owner_agent_id=owner_agent_id,
        role=role,
        db_prompt_blocks=rows,
    )
