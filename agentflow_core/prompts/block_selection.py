"""Select database block overrides without building a runtime catalog."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TypeVar

from agentflow_core.catalog_scope_policy import catalog_owner_reader
from agentflow_core.database.base import PromptBlockDefinition
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.prompts.block_registry import prompt_block_registry

logger = get_logger()


BlockT = TypeVar("BlockT", bound=PromptBlockDefinition)


def _block_targets_agent(
    block: PromptBlockDefinition,
    agent_name: str | None,
    owner_agent_id: str | None,
) -> bool:
    if agent_name is None:
        return True
    if block.owner_agent_id is not None:
        return owner_agent_id is not None and block.owner_agent_id == owner_agent_id
    return not block.agents or agent_name in block.agents


def filter_db_prompt_blocks_for_agent(
    blocks: Sequence[BlockT],
    agent_name: str | None,
    *,
    owner_agent_id: str | None = None,
    include_unavailable: bool = False,
    include_all_dynamic_overrides: bool = True,
) -> list[BlockT]:
    """Apply the same agent and availability filtering as ``load_db_prompt_blocks`` to preloaded rows."""
    can_read = catalog_owner_reader()
    filtered: list[BlockT] = []
    for block in blocks:
        if not can_read(block.owner_scope):
            continue
        if not include_unavailable and not block.available:
            continue
        if (
            include_unavailable
            and include_all_dynamic_overrides
            and agent_name is not None
            and block.type == "dynamic"
            and block.owner_agent_id is None
            and prompt_block_registry.get_block(block.name) is not None
        ):
            filtered.append(block)
            continue
        if _block_targets_agent(block, agent_name, owner_agent_id):
            filtered.append(block)
    if owner_agent_id is None:
        return filtered
    by_name: dict[str, BlockT] = {}
    for block in filtered:
        current = by_name.get(block.name)
        if current is None or block.owner_agent_id == owner_agent_id:
            by_name[block.name] = block
    return list(by_name.values())


def registered_prompt_block_overrides(blocks: list[PromptBlockDefinition]) -> dict[str, PromptBlockDefinition]:
    """Return DB rows that override code-registered prompt blocks.

    Dynamic rows override metadata for local builders. Static rows with the
    same name as a code-registered static block override that block's body for
    the current tenant instead of rendering as an extra runtime block.
    """
    overrides: dict[str, PromptBlockDefinition] = {}
    for block in blocks:
        reg = prompt_block_registry.get_block(block.name)
        if reg is None:
            if block.type == "static":
                overrides[block.name] = block
            continue
        if block.type != reg.block_type:
            logger.warning(
                f"Ignoring DB prompt block override {block.name!r}: row type {block.type!r} does not match "
                f"registered type {reg.block_type!r}",
                event="prompt.db_blocks.type_mismatch",
            )
            continue
        overrides[block.name] = block
    return overrides
