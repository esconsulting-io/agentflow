"""Helpers for DB-backed prompt block rows."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from framework.database.base import PromptBlockData
from framework.database.connection import get_current_tenant, get_database
from framework.logging.enhanced_logger import get_logger
from framework.prompts.agent_targets import validate_prompt_block_agents
from framework.prompts.block_registry import (
    PromptBlockRegistry,
    prompt_block_is_preloadable,
    prompt_block_registry,
    validate_prompt_block_name,
    validate_prompt_block_placement,
    validate_prompt_mode,
    validate_prompt_tags,
)
from framework.prompts.configuration import validate_prompt_block_ids
from framework.prompts.metadata_overrides import prompt_block_registrations_with_overrides
from framework.prompts.runtime_blocks import configured_dynamic_block_names
from framework.prompts.scope_policy import can_read_prompt_block
from framework.utils.shared_cache import SharedCache

logger = get_logger()

_DB_PROMPT_BLOCK_ROWS_CACHE_TTL_SEC = 120
_DB_PROMPT_BLOCK_ROWS_CACHE_MAX_ENTRIES = 200
_db_prompt_block_rows_cache = SharedCache(
    cache_name="db_prompt_block_rows",
    ttl_sec=_DB_PROMPT_BLOCK_ROWS_CACHE_TTL_SEC,
    max_local_entries=_DB_PROMPT_BLOCK_ROWS_CACHE_MAX_ENTRIES,
)
_PROMPT_BLOCK_ROW_REQUIRED_KEYS = {
    "id",
    "name",
    "description",
    "message",
    "type",
    "mode",
    "scope",
    "tags",
    "order",
    "ttl",
    "agents",
    "owner_agent_id",
    "owner_scope",
    "enabled",
    "revision",
    "created_by",
    "created_at",
    "updated_at",
    "body",
}
_PROMPT_BLOCK_ROW_OPTIONAL_KEYS = {"content", "previous"}


class PromptBlockRowsLoadError(RuntimeError):
    """Raised when DB-backed prompt block rows could not be loaded."""


def _prompt_block_rows_cache_key(tenant_id: str | None = None) -> str | None:
    resolved_tenant = tenant_id if isinstance(tenant_id, str) and tenant_id else get_current_tenant()
    if not isinstance(resolved_tenant, str) or not resolved_tenant:
        return None
    return f"{resolved_tenant}:active"


async def invalidate_db_prompt_block_rows_cache(tenant_id: str) -> None:
    cache_key = _prompt_block_rows_cache_key(tenant_id)
    if cache_key is not None:
        await _db_prompt_block_rows_cache.delete(cache_key)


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
        "owner_agent_id": block.owner_agent_id,
        "owner_scope": block.owner_scope,
        "enabled": block.enabled,
        "revision": block.revision,
        "created_by": block.created_by_user_id,
        "created_at": block.created_at.isoformat(),
        "updated_at": block.updated_at.isoformat(),
    }
    if include_body:
        data["body"] = block.body
        if isinstance(block.body, str):
            data["content"] = block.body
    if block.previous is not None:
        data["previous"] = block.previous
    return data


def _is_int_or_none(value: Any) -> bool:
    return value is None or (isinstance(value, int) and not isinstance(value, bool))


def _prompt_block_row_error(block: dict[str, Any]) -> str | None:
    keys = set(block)
    if not _PROMPT_BLOCK_ROW_REQUIRED_KEYS.issubset(keys) or keys.difference(
        _PROMPT_BLOCK_ROW_REQUIRED_KEYS | _PROMPT_BLOCK_ROW_OPTIONAL_KEYS
    ):
        return "keys do not match contract"

    for field in ("id", "name", "description", "message", "type", "mode", "scope", "created_at", "updated_at"):
        if not isinstance(block[field], str):
            return f"{field} must be a string"
    if not isinstance(block["agents"], list) or not all(isinstance(agent, str) for agent in block["agents"]):
        return "agents must be strings"
    try:
        validated_name = validate_prompt_block_name(block["name"])
        if validated_name != block["name"]:
            return "name cannot contain leading or trailing whitespace"
        validate_prompt_tags(block["tags"])
        validate_prompt_mode(block["mode"], default="cached")
        validate_prompt_block_placement(scope=block["scope"], message=block["message"], block_name=block["name"])
        validate_prompt_block_agents(block["agents"], allow_empty=True)
    except ValueError as exc:
        return str(exc)
    if block["type"] not in {"static", "dynamic"}:
        return "type must be 'static' or 'dynamic'"
    if not _is_int_or_none(block["order"]):
        return "order must be an integer"
    if not _is_int_or_none(block["ttl"]):
        return "ttl must be an integer"
    if not isinstance(block["enabled"], bool):
        return "enabled must be a boolean"
    if block["created_by"] is not None and not isinstance(block["created_by"], str):
        return "created_by must be a string"
    if block["owner_agent_id"] is not None and not isinstance(block["owner_agent_id"], str):
        return "owner_agent_id must be a string"
    if not isinstance(block["revision"], int) or isinstance(block["revision"], bool) or block["revision"] < 1:
        return "revision must be a positive integer"
    if block["body"] is not None and not isinstance(block["body"], str):
        return "body must be a string"
    if isinstance(block["body"], str) and not block["body"].strip():
        return "body cannot be blank"
    if block["type"] == "static" and block["body"] is None:
        return "static prompt blocks require body text"
    if block["body"] is None:
        if "content" in block:
            return "content requires body text"
    elif block.get("content") != block["body"]:
        return "content must match body text"
    if "previous" in block and not isinstance(block["previous"], dict):
        return "previous must be an object"
    return None


def _prompt_block_rows_from_cache(payload: Any) -> list[dict[str, Any]] | None:
    if not isinstance(payload, list):
        return None

    rows: list[dict[str, Any]] = []
    for index, block in enumerate(payload):
        if not isinstance(block, dict):
            logger.warning(f"Ignoring malformed cached prompt block row at index {index}: row must be an object")
            return None
        error = _prompt_block_row_error(block)
        if error is not None:
            logger.warning(f"Ignoring malformed cached prompt block row at index {index}: {error}")
            return None
        rows.append(dict(block))
    return rows


def _validate_prompt_block_rows(rows: list[dict[str, Any]]) -> None:
    for index, block in enumerate(rows):
        error = _prompt_block_row_error(block)
        if error is not None:
            raise ValueError(f"DB prompt block row at index {index} is malformed: {error}")


def validate_prompt_block_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fail closed on rows read outside ``load_db_prompt_blocks``, with the loader's error."""
    try:
        _validate_prompt_block_rows(rows)
    except ValueError as exc:
        logger.warning(f"Failed to load DB-backed prompt blocks: {exc}")
        raise PromptBlockRowsLoadError("Failed to load DB-backed prompt blocks") from exc
    return rows


def _block_targets_agent(
    block: dict[str, Any],
    agent_name: str | None,
    owner_agent_id: str | None,
) -> bool:
    if agent_name is None:
        return True
    block_owner_agent_id = block["owner_agent_id"]
    if block_owner_agent_id is not None:
        return owner_agent_id is not None and block_owner_agent_id == owner_agent_id
    agents = block["agents"]
    return not agents or agent_name in agents


def filter_db_prompt_blocks_for_agent(
    blocks: list[dict[str, Any]],
    agent_name: str | None,
    *,
    owner_agent_id: str | None = None,
    include_disabled: bool = False,
    include_all_dynamic_overrides: bool = True,
) -> list[dict[str, Any]]:
    """Apply the same agent/enablement filtering as ``load_db_prompt_blocks`` to preloaded rows."""
    filtered: list[dict[str, Any]] = []
    for block in blocks:
        if not can_read_prompt_block(block):
            continue
        if not include_disabled and block["enabled"] is False:
            continue
        if (
            include_disabled
            and include_all_dynamic_overrides
            and agent_name is not None
            and block["type"] == "dynamic"
            and block["owner_agent_id"] is None
            and prompt_block_registry.get_block(block["name"]) is not None
        ):
            filtered.append(block)
            continue
        if _block_targets_agent(block, agent_name, owner_agent_id):
            filtered.append(block)
    if owner_agent_id is None:
        return filtered
    by_name: dict[str, dict[str, Any]] = {}
    for block in filtered:
        current = by_name.get(block["name"])
        if current is None or block["owner_agent_id"] == owner_agent_id:
            by_name[block["name"]] = block
    return list(by_name.values())


async def load_db_prompt_blocks(
    agent_name: str | None = None,
    *,
    owner_agent_id: str | None = None,
    include_disabled: bool = False,
    include_all_dynamic_overrides: bool = True,
) -> list[dict[str, Any]]:
    """Load active DB-backed prompt blocks.

    A DB load failure is not equivalent to "no tenant overrides." If a tenant
    disabled a code block, silently returning ``[]`` would fail open and bring
    it back. Raise so the caller can fail the turn instead of inventing an
    empty override set.
    """
    cache_key = _prompt_block_rows_cache_key()
    try:
        cached = await _db_prompt_block_rows_cache.get(cache_key) if cache_key is not None else None
        cached_blocks = _prompt_block_rows_from_cache(cached)
        if cached_blocks is not None:
            blocks = cached_blocks
        else:
            db = await get_database()
            rows = await db.list_prompt_blocks(agent_name=None, include_all_owned=True, include_previous=False)
            blocks = [prompt_block_data_to_dict(row, include_body=True) for row in rows]
            _validate_prompt_block_rows(blocks)
            if cache_key is not None:
                await _db_prompt_block_rows_cache.set(cache_key, blocks)
        return filter_db_prompt_blocks_for_agent(
            blocks,
            agent_name,
            owner_agent_id=owner_agent_id,
            include_disabled=include_disabled,
            include_all_dynamic_overrides=include_all_dynamic_overrides,
        )
    except Exception as exc:  # noqa: BLE001 - caller decides whether row-load failure aborts the turn
        logger.warning(f"Failed to load DB-backed prompt blocks for agent {agent_name!r}: {exc}")
        raise PromptBlockRowsLoadError("Failed to load DB-backed prompt blocks") from exc


def dynamic_prompt_block_overrides(blocks: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {block["name"]: block for block in blocks if block["type"] == "dynamic"}


def registered_prompt_block_overrides(blocks: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Return DB rows that override code-registered prompt blocks.

    Dynamic rows override metadata for local builders. Static rows with the
    same name as a code-registered static block override that block's body for
    the current tenant instead of rendering as an extra runtime block.
    """
    overrides: dict[str, dict[str, Any]] = {}
    for block in blocks:
        name = block["name"]
        reg = prompt_block_registry.get_block(name)
        if reg is None:
            if block["type"] == "static":
                override = dict(block)
                override["content"] = block["body"]
                overrides[name] = override
            continue
        block_type = block["type"]
        if block_type != reg.block_type:
            logger.warning(
                f"Ignoring DB prompt block override {name!r}: row type {block_type!r} does not match "
                f"registered type {reg.block_type!r}"
            )
            continue
        override = dict(block)
        body = block["body"]
        if block_type == "dynamic":
            if body is not None:
                override["content"] = body
            overrides[name] = override
            continue
        if block_type == "static":
            override["content"] = body
            overrides[name] = override
    return overrides


def runtime_db_prompt_blocks(
    blocks: list[dict[str, Any]],
    *,
    prompt_config: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Return DB prompt blocks that should render as runtime additions."""
    selected_ids = None
    if isinstance(prompt_config, Mapping) and "block_ids" in prompt_config:
        selected_ids = set(validate_prompt_block_ids(prompt_config["block_ids"], field_name="block_ids"))
    runtime_blocks: list[dict[str, Any]] = []
    for block in blocks:
        # Static blocks are rendered by the configured system-prompt builder.
        # Returning them here as runtime additions would duplicate every
        # selected DB-only static block in the final system message.
        if block["type"] == "static":
            continue
        if prompt_block_registry.get_block(block["name"]) is not None:
            continue
        if selected_ids is not None and block["name"] not in selected_ids:
            continue
        runtime_block = dict(block)
        if runtime_block.get("scope") is None:
            runtime_block["scope"] = "conversation"
        runtime_blocks.append(runtime_block)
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
    db_prompt_blocks: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Build local dynamic blocks using DB metadata overrides plus DB static rows."""
    if db_prompt_blocks is None:
        agent_db_prompt_blocks = await load_db_prompt_blocks(
            agent_name,
            owner_agent_id=owner_agent_id,
            include_disabled=True,
        )
    else:
        agent_db_prompt_blocks = filter_db_prompt_blocks_for_agent(
            db_prompt_blocks,
            agent_name,
            owner_agent_id=owner_agent_id,
            include_disabled=True,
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
    )
    return context_blocks, agent_db_prompt_blocks


__all__ = [
    "PromptBlockRowsLoadError",
    "build_registered_prompt_blocks",
    "dynamic_prompt_block_overrides",
    "filter_db_prompt_blocks_for_agent",
    "invalidate_db_prompt_block_rows_cache",
    "load_db_prompt_blocks",
    "prompt_block_data_to_dict",
    "registered_prompt_block_overrides",
    "runtime_db_prompt_blocks",
    "validate_prompt_block_rows",
]
