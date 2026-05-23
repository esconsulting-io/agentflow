"""Helpers for DB-backed prompt block rows."""

from __future__ import annotations

from typing import Any

from framework.database.base import PromptBlockData
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.prompts.block_registry import PromptBlockRegistry, prompt_block_is_preloadable, prompt_block_registry
from framework.prompts.metadata_overrides import effective_prompt_block_override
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
    return data


async def load_db_prompt_blocks(
    agent_name: str | None = None,
    *,
    include_disabled: bool = False,
) -> list[dict[str, Any]]:
    """Load active DB-backed prompt blocks, degrading gracefully on DB errors."""
    try:
        db = await get_database()
        rows = await db.list_prompt_blocks(agent_name=None if include_disabled else agent_name)
        if include_disabled and agent_name is not None:
            rows = [row for row in rows if row.type == "dynamic" or not row.agents or agent_name in row.agents]
        return [prompt_block_data_to_dict(row, include_body=True) for row in rows if include_disabled or row.enabled]
    except Exception as exc:  # noqa: BLE001 - prompt block DB rows are non-critical context
        logger.warning(f"Failed to load DB-backed prompt blocks for agent {agent_name!r}: {exc}")
        return []


def dynamic_prompt_block_overrides(blocks: list[dict[str, Any]] | None) -> dict[str, dict[str, Any]]:
    return {
        block["name"]: block
        for block in blocks or []
        if isinstance(block, dict) and block.get("type") == "dynamic" and isinstance(block.get("name"), str)
    }


async def build_registered_prompt_blocks(
    agent_name: str,
    *,
    registry: PromptBlockRegistry = prompt_block_registry,
    preload_only: bool = False,
    names: list[str] | None = None,
    prompt_config: dict[str, Any] | None = None,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Build local dynamic blocks using DB metadata overrides plus DB static rows."""
    db_prompt_blocks = await load_db_prompt_blocks(agent_name, include_disabled=True)
    metadata_overrides = dynamic_prompt_block_overrides(db_prompt_blocks)
    if preload_only:
        names = [
            reg.name
            for reg in registry.list(None if metadata_overrides else agent_name, block_type="dynamic")
            if prompt_block_is_preloadable(
                reg, effective_prompt_block_override(agent_name, metadata_overrides.get(reg.name))
            )
        ]
        if not names:
            return {}, db_prompt_blocks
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
    return context_blocks, db_prompt_blocks


__all__ = [
    "build_registered_prompt_blocks",
    "dynamic_prompt_block_overrides",
    "load_db_prompt_blocks",
    "prompt_block_data_to_dict",
]
