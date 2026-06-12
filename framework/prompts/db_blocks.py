"""Helpers for DB-backed prompt block rows."""

from __future__ import annotations

from typing import Any

from framework.database.base import PromptBlockData
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.prompts.block_registry import PromptBlockRegistry, prompt_block_is_preloadable, prompt_block_registry
from framework.prompts.metadata_overrides import prompt_block_registrations_with_overrides
from framework.prompts.runtime_blocks import configured_dynamic_block_names

logger = get_logger()


def prompt_block_data_to_dict(block: PromptBlockData, *, include_body: bool = True) -> dict[str, Any]:
    data = {
        "id": block.id,
        "name": block.name,
        "description": block.description,
        "message": block.message,
        "type": block.type,
        "mode": block.mode,
        "scope": block.scope,
        "tags": block.tags,
        "order": block.order,
        "ttl": block.ttl,
        "agents": block.agents,
        "enabled": block.enabled,
        "created_by": block.created_by_user_id,
        "created_at": block.created_at,
        "updated_at": block.updated_at,
    }
    if include_body:
        data["body"] = block.body
        if isinstance(block.body, str):
            data["content"] = block.body
    if block.previous is not None:
        data["previous"] = block.previous
    return data


def _block_targets_agent(block: dict[str, Any], agent_name: str | None) -> bool:
    if agent_name is None:
        return True
    agents = block.get("agents")
    return not agents or (isinstance(agents, list) and agent_name in agents)


def filter_db_prompt_blocks_for_agent(
    blocks: list[dict[str, Any]],
    agent_name: str | None,
    *,
    include_disabled: bool = False,
    include_all_dynamic_overrides: bool = True,
) -> list[dict[str, Any]]:
    """Apply the same agent/enablement filtering as ``load_db_prompt_blocks`` to preloaded rows."""
    filtered: list[dict[str, Any]] = []
    for block in blocks:
        if not include_disabled and block.get("enabled") is False:
            continue
        if (
            include_disabled
            and include_all_dynamic_overrides
            and agent_name is not None
            and block.get("type") == "dynamic"
        ):
            filtered.append(block)
            continue
        if _block_targets_agent(block, agent_name):
            filtered.append(block)
    return filtered


async def load_db_prompt_blocks(
    agent_name: str | None = None,
    *,
    include_disabled: bool = False,
    include_all_dynamic_overrides: bool = True,
) -> list[dict[str, Any]]:
    """Load active DB-backed prompt blocks, degrading gracefully on DB errors."""
    try:
        db = await get_database()
        list_agent_name = None if include_disabled and include_all_dynamic_overrides else agent_name
        rows = await db.list_prompt_blocks(agent_name=list_agent_name)
        blocks = [prompt_block_data_to_dict(row, include_body=True) for row in rows]
        return filter_db_prompt_blocks_for_agent(
            blocks,
            agent_name,
            include_disabled=include_disabled,
            include_all_dynamic_overrides=include_all_dynamic_overrides,
        )
    except Exception as exc:  # noqa: BLE001 - prompt block DB rows are non-critical context
        logger.warning(f"Failed to load DB-backed prompt blocks for agent {agent_name!r}: {exc}")
        return []


def dynamic_prompt_block_overrides(blocks: list[dict[str, Any]] | None) -> dict[str, dict[str, Any]]:
    return {
        block["name"]: block
        for block in blocks or []
        if isinstance(block, dict) and block.get("type") == "dynamic" and isinstance(block.get("name"), str)
    }


def registered_prompt_block_overrides(blocks: list[dict[str, Any]] | None) -> dict[str, dict[str, Any]]:
    """Return DB rows that override code-registered prompt blocks.

    Dynamic rows override metadata for local builders. Static rows with the
    same name as a code-registered static block override that block's body for
    the current tenant instead of rendering as an extra runtime block.
    """
    overrides: dict[str, dict[str, Any]] = {}
    for block in blocks or []:
        if not isinstance(block, dict):
            continue
        name = block.get("name")
        if not isinstance(name, str):
            continue
        reg = prompt_block_registry.get_block(name)
        if reg is None:
            continue
        block_type = block.get("type")
        if block_type == "dynamic" and reg.block_type == "dynamic":
            override = dict(block)
            body = block.get("body")
            if isinstance(body, str):
                override["content"] = body
            overrides[name] = override
            continue
        body = block.get("body")
        if block_type == "static" and reg.block_type == "static":
            override = dict(block)
            if isinstance(body, str):
                override["content"] = body
            overrides[name] = override
    return overrides


def runtime_db_prompt_blocks(blocks: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Return DB prompt blocks that should render as runtime additions."""
    runtime_blocks: list[dict[str, Any]] = []
    for block in blocks or []:
        if not isinstance(block, dict):
            continue
        name = block.get("name")
        if isinstance(name, str) and prompt_block_registry.get_block(name) is not None:
            continue
        runtime_blocks.append(block)
    return runtime_blocks


async def build_registered_prompt_blocks(
    agent_name: str,
    *,
    registry: PromptBlockRegistry = prompt_block_registry,
    preload_only: bool = False,
    names: list[str] | None = None,
    prompt_config: dict[str, Any] | None = None,
    db_prompt_blocks: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Build local dynamic blocks using DB metadata overrides plus DB static rows."""
    if db_prompt_blocks is None:
        agent_db_prompt_blocks = await load_db_prompt_blocks(agent_name, include_disabled=True)
    else:
        agent_db_prompt_blocks = filter_db_prompt_blocks_for_agent(
            db_prompt_blocks,
            agent_name,
            include_disabled=True,
        )
    metadata_overrides = dynamic_prompt_block_overrides(agent_db_prompt_blocks)
    if preload_only:
        names = [
            reg.name
            for reg, override in prompt_block_registrations_with_overrides(
                agent_name=agent_name,
                registrations=registry.list(None if metadata_overrides else agent_name, block_type="dynamic"),
                overrides=metadata_overrides,
            )
            if prompt_block_is_preloadable(reg, override)
        ]
        if not names:
            return {}, agent_db_prompt_blocks
    elif names is None and prompt_config is not None:
        names = configured_dynamic_block_names(
            agent_name,
            prompt_config,
            prompt_block_overrides=metadata_overrides,
            registry=registry,
        )
    context_blocks = await registry.build_blocks(
        agent_name,
        block_type="dynamic",
        names=names,
        metadata_overrides=metadata_overrides,
    )
    return context_blocks, agent_db_prompt_blocks


__all__ = [
    "build_registered_prompt_blocks",
    "dynamic_prompt_block_overrides",
    "filter_db_prompt_blocks_for_agent",
    "load_db_prompt_blocks",
    "prompt_block_data_to_dict",
    "registered_prompt_block_overrides",
    "runtime_db_prompt_blocks",
]
