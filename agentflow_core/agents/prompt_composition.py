"""Load and compose the active turn’s saved and candidate prompt blocks."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from typing import Any

from agentflow_core.database.base import PromptBlockDefinition
from agentflow_core.database.proposed_assignments import active_proposed_setup
from agentflow_core.domain_errors import DomainOperationError
from agentflow_core.prompts.catalog import append_prompt_block_ids, build_agent_prompt_block_catalog
from agentflow_core.prompts.prompt_config_service import get_prompt_config_service
from agentflow_core.utils.inline_prompt_block import InlinePromptBlock


async def load_prompt_configs(user_id: str | None) -> dict[str, Any]:
    """Load effective prompt configs (defaults + user overrides) for a user."""
    prompt_config_service = await get_prompt_config_service()
    return await prompt_config_service.list_effective_prompt_configs(user_id=user_id)


def _prompt_config_for_agent(prompt_configs: Any, agent: Any) -> dict[str, Any] | None:
    if not isinstance(prompt_configs, dict):
        return None
    agent_id = getattr(agent, "_db_agent_id", None)
    if not isinstance(agent_id, str) or not agent_id:
        return None
    config = prompt_configs.get(agent_id)
    return config if isinstance(config, dict) else None


async def load_turn_prompt_configs(user_id: str | None, agent: Any, removals: list[str] | None) -> dict[str, Any]:
    """Load a turn's prompt configs with its removed block IDs dropped from the root agent's composition.

    Every removal must name a block the agent composes; otherwise the turn is refused as invalid.
    """
    prompt_configs = await load_prompt_configs(user_id)
    if not removals:
        return prompt_configs
    config = _prompt_config_for_agent(prompt_configs, agent)
    if config is None:
        raise DomainOperationError("validation", "Prompt block removals require the agent's saved prompt composition")
    missing = sorted(set(removals) - set(config["block_ids"]))
    if missing:
        raise DomainOperationError("validation", f"Cannot remove prompt blocks the agent does not compose: {missing}")
    return {
        **prompt_configs,
        agent._db_agent_id: {
            **config,
            "block_ids": [block_id for block_id in config["block_ids"] if block_id not in removals],
        },
    }


async def compose_candidate_blocks(
    agent: Any,
    prompt_configs_task: Awaitable[dict[str, Any]],
    rows_task: Awaitable[list[PromptBlockDefinition]],
    added: list[InlinePromptBlock],
) -> tuple[dict[str, Any], list[PromptBlockDefinition]]:
    """Place a candidate's added blocks, inline and saved, in the root agent's composition as a save would."""
    prompt_configs, rows = await asyncio.gather(prompt_configs_task, rows_task)
    setup = active_proposed_setup(agent._db_agent_id)
    added_ids = set() if setup is None else set(setup.prompt_block_ids)
    if not added and not added_ids:
        return prompt_configs, rows
    config = _prompt_config_for_agent(prompt_configs, agent)
    if config is None:
        raise DomainOperationError("validation", "Added prompt blocks require the agent's saved prompt composition")
    names = {block.name for block in added}
    if len(names) != len(added) or names.intersection(config["block_ids"]):
        raise DomainOperationError("validation", f"Added prompt blocks need new, distinct names: {sorted(names)}")
    agent_id = agent._db_agent_id
    composed_rows = [row for row in rows if not (row.name in names and row.owner_agent_id == agent_id)]
    composed_rows.extend(
        PromptBlockDefinition(
            **block.model_dump(exclude={"description", "enabled"}),
            description=block.description or "",
            agents=[],
            owner_agent_id=agent_id,
            owner_scope=None,
            available=True,
            revision=1,
        )
        for block in added
    )
    catalog = build_agent_prompt_block_catalog(
        agent_name=agent.name, owner_agent_id=agent_id, role=agent.role, db_prompt_blocks=composed_rows
    )
    block_ids = append_prompt_block_ids(catalog, config["block_ids"], names | added_ids)
    return {**prompt_configs, agent_id: {**config, "block_ids": block_ids}}, composed_rows
