"""Helpers for DB-backed prompt block rows."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, TypeVar

from framework.catalog_scope_policy import can_read_catalog_owner
from framework.database.base import PromptBlockDefinition
from framework.database.connection import get_database
from framework.database.prompt_store import PromptStore
from framework.logging.enhanced_logger import get_logger
from framework.prompts.block_registry import (
    PromptBlockRegistry,
    PromptMessage,
    prompt_block_is_preloadable,
    prompt_block_registry,
)
from framework.prompts.configuration import validate_prompt_block_ids
from framework.prompts.metadata_overrides import prompt_block_registrations_with_overrides
from framework.prompts.runtime_blocks import configured_dynamic_block_names
from framework.security.redaction import exception_log_data

logger = get_logger()

BlockT = TypeVar("BlockT", bound=PromptBlockDefinition)


class PromptBlockRowsLoadError(RuntimeError):
    """Raised when DB-backed prompt block rows could not be loaded."""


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
    filtered: list[BlockT] = []
    for block in blocks:
        if not can_read_catalog_owner(block.owner_scope):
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
    "registered_prompt_block_overrides",
    "runtime_db_prompt_blocks",
]
