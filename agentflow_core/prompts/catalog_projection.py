"""Async prompt-block catalog projection shared by API endpoints and services.

The catalog for an agent is the set of prompt blocks that target it, projected
with tenant DB overrides applied. The prompt-configuration endpoints, agent lab,
the new-agent template and sub-agent creation all read it through this module.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from agentflow_core.database.base import PromptBlockDefinition
from agentflow_core.prompts.catalog import PromptBlockCatalogItem, build_agent_prompt_block_catalog
from agentflow_core.prompts.db_blocks import load_db_prompt_blocks


async def load_agent_prompt_block_catalog(
    agent_name: str,
    *,
    owner_agent_id: str | None,
    role: Any = None,
    rows: Sequence[PromptBlockDefinition] | None = None,
) -> list[PromptBlockCatalogItem]:
    """Load the canonical Prompt Builder catalog for one agent.

    ``owner_agent_id`` scopes agent-owned block shadows; ``None`` projects a
    prospective agent that owns no blocks yet. ``rows`` lets callers supply an
    already-loaded (or projected/draft) row set instead of reading from the DB.
    """
    if rows is None:
        rows = await load_db_prompt_blocks(None, include_unavailable=True)
    return build_agent_prompt_block_catalog(
        agent_name=agent_name,
        owner_agent_id=owner_agent_id,
        role=role,
        db_prompt_blocks=rows,
    )
