"""Helpers for DB-backed prompt block rows."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from agentflow_core.database.base import PromptBlockDefinition
from agentflow_core.database.connection import get_database
from agentflow_core.database.prompt_store import PromptStore
from agentflow_core.prompts.block_registry import (
    PromptBlockRegistry,
    prompt_block_is_preloadable,
    prompt_block_registry,
)
from agentflow_core.prompts.block_selection import filter_db_prompt_blocks_for_agent, logger
from agentflow_core.prompts.metadata_overrides import prompt_block_registrations_with_overrides
from agentflow_core.prompts.runtime_blocks import configured_dynamic_block_names
from agentflow_core.security.redaction import exception_log_data
from agentflow_core.utils.prompt_validation import PromptMessage, validate_prompt_block_ids


class PromptBlockRowsLoadError(RuntimeError):
    """Raised when DB-backed prompt block rows could not be loaded."""


async def load_db_prompt_blocks(
    agent_name: str | None = None,
    *,
    owner_agent_id: str | None = None,
    include_unavailable: bool = False,
    include_all_dynamic_overrides: bool = True,
) -> list[PromptBlockDefinition]:
    """Load DB-backed prompt blocks from the tenant database on every call.

    A DB load failure is not equivalent to "no tenant overrides." If a tenant
    made a code block unavailable, silently returning ``[]`` would fail open and bring
    it back. Raise so the caller can fail the turn instead of inventing an
    empty override set.
    """
    try:
        db = await get_database()
        rows: list[PromptBlockDefinition] = [
            *await PromptStore(db).list_prompt_blocks(agent_name=None, include_all_owned=True, include_previous=False)
        ]
        return filter_db_prompt_blocks_for_agent(
            rows,
            agent_name,
            owner_agent_id=owner_agent_id,
            include_unavailable=include_unavailable,
            include_all_dynamic_overrides=include_all_dynamic_overrides,
        )
    except Exception as exc:  # noqa: BLE001 - caller decides whether row-load failure aborts the turn
        logger.warning(
            "Failed to load DB-backed prompt blocks",
            event="prompt.db_blocks.load_failed",
            data={"agent_name": agent_name, **exception_log_data(exc)},
        )
        raise PromptBlockRowsLoadError("Failed to load DB-backed prompt blocks") from exc


def dynamic_prompt_block_overrides(blocks: list[PromptBlockDefinition]) -> dict[str, PromptBlockDefinition]:
    return {block.name: block for block in blocks if block.type == "dynamic"}


def runtime_db_prompt_blocks(
    blocks: list[PromptBlockDefinition],
    *,
    prompt_config: Mapping[str, Any] | None = None,
) -> list[PromptBlockDefinition]:
    """Return DB prompt blocks that should render as runtime additions."""
    selected_ids = None
    if isinstance(prompt_config, Mapping) and "block_ids" in prompt_config:
        selected_ids = set(validate_prompt_block_ids(prompt_config["block_ids"], field_name="block_ids"))
    runtime_blocks: list[PromptBlockDefinition] = []
    for block in blocks:
        # Static blocks are rendered by the configured system-prompt builder.
        # Returning them here as runtime additions would duplicate every
        # selected DB-only static block in the final system message.
        if block.type == "static" or not block.available:
            continue
        if prompt_block_registry.get_block(block.name) is not None:
            continue
        if selected_ids is not None and block.name not in selected_ids:
            continue
        runtime_blocks.append(block)
    return runtime_blocks


async def build_registered_prompt_blocks(
    agent_name: str,
    *,
    owner_agent_id: str | None = None,
    role: Any = None,
    registry: PromptBlockRegistry = prompt_block_registry,
    preload_only: bool = False,
    names: list[str] | None = None,
    exclude_names: tuple[str, ...] = (),
    prompt_config: dict[str, Any] | None = None,
    db_prompt_blocks: list[PromptBlockDefinition] | None = None,
    user_timezone: str | None = None,
    message: PromptMessage | None = None,
    raise_on_error: bool = False,
) -> tuple[dict[str, str], list[PromptBlockDefinition]]:
    """Build local dynamic blocks using DB metadata overrides plus DB static rows.

    ``message`` and ``raise_on_error`` are passed to ``PromptBlockRegistry.build_blocks``.
    """
    if db_prompt_blocks is None:
        agent_db_prompt_blocks = await load_db_prompt_blocks(
            agent_name,
            owner_agent_id=owner_agent_id,
            include_unavailable=True,
        )
    else:
        agent_db_prompt_blocks = filter_db_prompt_blocks_for_agent(
            db_prompt_blocks,
            agent_name,
            owner_agent_id=owner_agent_id,
            include_unavailable=True,
        )
    metadata_overrides = dynamic_prompt_block_overrides(agent_db_prompt_blocks)
    if preload_only:
        names = [
            reg.name
            for reg, override in prompt_block_registrations_with_overrides(
                agent_name=agent_name,
                registrations=registry.list(
                    None if metadata_overrides else agent_name,
                    block_type="dynamic",
                ),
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
            role=role,
            prompt_block_overrides=metadata_overrides,
            db_prompt_blocks=agent_db_prompt_blocks,
            registry=registry,
        )
    if exclude_names:
        candidate_names = (
            names if names is not None else [reg.name for reg in registry.list(None, block_type="dynamic")]
        )
        names = [name for name in candidate_names if name not in exclude_names]
    context_blocks = await registry.build_blocks(
        agent_name,
        names=names,
        metadata_overrides=metadata_overrides,
        user_timezone=user_timezone,
        raise_on_error=raise_on_error,
        message=message,
    )
    return context_blocks, agent_db_prompt_blocks


__all__ = [
    "PromptBlockRowsLoadError",
    "build_registered_prompt_blocks",
    "dynamic_prompt_block_overrides",
    "filter_db_prompt_blocks_for_agent",
    "load_db_prompt_blocks",
    "runtime_db_prompt_blocks",
]
