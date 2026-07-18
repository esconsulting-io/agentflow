"""
Service for persisted per-agent prompt assembly config.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from copy import deepcopy
from datetime import datetime, timezone
from functools import partial
from typing import Any, overload
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.base import PromptConfigData, PromptRevisionConflict
from framework.database.connection import get_current_tenant, get_database
from framework.prompts.block_registry import (
    default_prompt_block_message,
    default_prompt_block_mode,
    invalidate_prompt_block_cache,
    prompt_block_registry,
    resolve_prompt_block_placement,
)
from framework.prompts.configuration import (
    validate_prompt_block_ids,
    validate_prompt_custom_instructions,
)
from framework.prompts.db_blocks import invalidate_db_prompt_block_rows_cache, prompt_block_data_to_dict
from framework.prompts.user_templates import validate_user_prompt_template
from framework.utils.shared_cache import SharedCache

_PROMPT_CONFIG_CACHE_TTL_SEC = 120
_PROMPT_CONFIG_CACHE_MAX_ENTRIES = 500
_prompt_config_cache = SharedCache(
    cache_name="prompt_config",
    ttl_sec=_PROMPT_CONFIG_CACHE_TTL_SEC,
    max_local_entries=_PROMPT_CONFIG_CACHE_MAX_ENTRIES,
)
_PROMPT_CONFIG_CACHE_KEYS = {
    "block_ids",
    "custom_instructions",
    "last_updated",
    "configuration_source",
    "revision",
}


def _cache_block_ids_valid(block_ids: Any) -> bool:
    try:
        validate_prompt_block_ids(block_ids)
    except ValueError:
        return False
    return True


def _prompt_config_cache_key(user_id: str | None) -> str | None:
    tenant = get_current_tenant()
    if not isinstance(tenant, str) or not tenant:
        return None
    return f"{tenant}:{user_id}" if user_id is not None else tenant


def _prompt_configs_from_cache(payload: Any) -> dict[str, dict[str, Any]] | None:
    if not isinstance(payload, dict):
        return None

    configs: dict[str, dict[str, Any]] = {}
    for agent_id, config in payload.items():
        if not isinstance(agent_id, str) or not agent_id or agent_id.strip() != agent_id:
            return None
        if not isinstance(config, dict):
            return None
        if set(config) != _PROMPT_CONFIG_CACHE_KEYS:
            return None
        block_ids = config.get("block_ids")
        if not _cache_block_ids_valid(block_ids):
            return None
        custom_instructions = config.get("custom_instructions")
        if custom_instructions is not None and (
            not isinstance(custom_instructions, str)
            or not custom_instructions
            or custom_instructions.strip() != custom_instructions
        ):
            return None
        last_updated = config.get("last_updated")
        if not isinstance(last_updated, str) or not last_updated:
            return None
        if config.get("configuration_source") not in {"system_default", "tenant_custom", "user_override"}:
            return None
        revision = config.get("revision")
        if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
            return None
        configs[agent_id] = deepcopy(config)
    return configs


class PromptConfigService:
    """Owns prompt config persistence and runtime precedence resolution."""

    async def get_effective_prompt_config(self, *, agent_id: str, user_id: str) -> dict[str, Any] | None:
        configs = await self.list_effective_prompt_configs(user_id=user_id)
        config = configs.get(agent_id)
        return deepcopy(config) if isinstance(config, dict) else None

    async def list_effective_prompt_configs(self, *, user_id: str | None = None) -> dict[str, dict[str, Any]]:
        cache_key = _prompt_config_cache_key(user_id)
        if cache_key is not None:
            cached = await _prompt_config_cache.get(cache_key)
            cached_configs = _prompt_configs_from_cache(cached)
            if cached_configs is not None:
                return cached_configs
        db = await get_database()
        defaults = await db.list_prompt_default_configs()
        user_overrides = await db.list_prompt_configs_for_user(user_id) if user_id is not None else []
        resolved: dict[str, dict[str, Any]] = {config.agent_id: self.to_runtime_config(config) for config in defaults}
        for config in user_overrides:
            resolved[config.agent_id] = self.to_runtime_config(config)
        if cache_key is not None:
            await _prompt_config_cache.set(cache_key, deepcopy(resolved))
        return resolved

    async def get_tenant_prompt_config(self, *, agent_id: str) -> PromptConfigData | None:
        db = await get_database()
        return await db.get_prompt_config(agent_id, None)

    @overload
    async def publish_tenant_prompt_config(
        self,
        *,
        agent_id: str,
        block_ids: list[str],
        custom_instructions: str | None,
        actor_user_id: str,
        expected_revision: int | None,
        block_mutations: list[dict[str, Any]],
        session: None = None,
    ) -> PromptConfigData: ...

    @overload
    async def publish_tenant_prompt_config(
        self,
        *,
        agent_id: str,
        block_ids: list[str],
        custom_instructions: str | None,
        actor_user_id: str,
        expected_revision: int | None,
        block_mutations: list[dict[str, Any]],
        session: AsyncSession,
    ) -> tuple[PromptConfigData, Callable[[], Awaitable[None]]]: ...

    async def publish_tenant_prompt_config(
        self,
        *,
        agent_id: str,
        block_ids: list[str],
        custom_instructions: str | None,
        actor_user_id: str,
        expected_revision: int | None,
        block_mutations: list[dict[str, Any]],
        session: AsyncSession | None = None,
    ) -> PromptConfigData | tuple[PromptConfigData, Callable[[], Awaitable[None]]]:
        """Publish a tenant-default prompt config, optionally joining a caller's transaction.

        When ``session`` is ``None`` the database layer commits internally, so the cache
        invalidation runs here (correctly post-commit). When a ``session`` is passed the
        caller commits later, so invalidation must not run yet — it would let a concurrent
        read repopulate the cache with pre-commit data. In that case the persisted row is
        returned alongside a deferred callable the caller invokes *after* it commits.
        """
        db = await get_database()
        before_config = await db.get_prompt_config(agent_id, None)
        rows = await db.list_prompt_blocks(include_all_owned=True)
        materialized = self._materialize_block_mutations(
            agent_id=agent_id,
            rows=rows,
            block_mutations=block_mutations,
        )
        validated_custom_instructions = validate_prompt_custom_instructions(custom_instructions)
        if validated_custom_instructions is not None:
            raise ValueError("custom_instructions require legacy prompt import and are unavailable in block authority")
        validated_block_ids = validate_prompt_block_ids(block_ids, field_name="block_ids")
        try:
            persisted = await db.publish_tenant_prompt_config(
                agent_id=agent_id,
                block_ids=validated_block_ids,
                custom_instructions=validated_custom_instructions,
                actor_user_id=actor_user_id,
                expected_revision=expected_revision,
                block_mutations=materialized,
                configuration_source="tenant_custom",
                db_backed_block_ids=_db_backed_block_ids(validated_block_ids),
                session=session,
            )
        except PromptRevisionConflict as exc:
            raise PromptConfigRevisionConflict.from_db_conflict(exc) from exc
        if session is not None:
            return persisted, partial(self._invalidate_after_publish, before_config, persisted, block_mutations)
        await self._invalidate_after_publish(before_config, persisted, block_mutations)
        return persisted

    async def _invalidate_after_publish(
        self,
        before_config: PromptConfigData | None,
        persisted: PromptConfigData,
        block_mutations: list[dict[str, Any]],
    ) -> None:
        """Drop the prompt-config (and any mutated block) caches after a publish commits.

        A no-op publish (revision unchanged) touched nothing, so it invalidates nothing.
        Must run only after the publish is committed; a concurrent read would otherwise
        repopulate the cache with stale pre-commit data.
        """
        if before_config is not None and before_config.revision == persisted.revision:
            return
        await self.invalidate_prompt_config_cache()
        tenant = get_current_tenant()
        if block_mutations and isinstance(tenant, str) and tenant:
            await invalidate_db_prompt_block_rows_cache(tenant)
            for mutation in block_mutations:
                invalidate_prompt_block_cache(mutation["block_id"], tenant_id=tenant)

    async def preview_tenant_prompt_state(
        self,
        *,
        agent_id: str,
        block_ids: list[str],
        custom_instructions: str | None,
        block_mutations: list[dict[str, Any]],
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Apply one unpublished Prompt Builder draft entirely in memory."""
        db = await get_database()
        rows = await db.list_prompt_blocks(include_all_owned=True)
        materialized = self._materialize_block_mutations(
            agent_id=agent_id,
            rows=rows,
            block_mutations=block_mutations,
        )
        projected = [prompt_block_data_to_dict(row, include_body=True) for row in rows]
        now = datetime.now(timezone.utc).isoformat()
        for mutation in materialized:
            block_id = mutation["block_id"]
            projected = [
                row for row in projected if not (row["name"] == block_id and row["owner_agent_id"] == agent_id)
            ]
            if mutation["action"] == "reset":
                continue
            projected.append(
                {
                    "id": f"draft:{uuid.uuid4()}",
                    "name": block_id,
                    "description": mutation["description"],
                    "message": mutation["message"],
                    "type": mutation["type"],
                    "mode": mutation["mode"],
                    "scope": mutation["scope"],
                    "tags": mutation["tags"],
                    "order": mutation["order"],
                    "ttl": mutation["ttl"],
                    "agents": [],
                    "owner_agent_id": agent_id,
                    "enabled": mutation["enabled"],
                    "revision": mutation.get("expected_revision") or 1,
                    "created_by": None,
                    "created_at": now,
                    "updated_at": now,
                    "body": mutation["body"],
                    "content": mutation["body"],
                }
            )
        validated_custom = validate_prompt_custom_instructions(custom_instructions)
        if validated_custom is not None:
            raise ValueError("custom_instructions require legacy prompt import and are unavailable in block authority")
        return (
            {
                "block_ids": validate_prompt_block_ids(block_ids, field_name="block_ids"),
                "custom_instructions": None,
            },
            projected,
        )

    def _materialize_block_mutations(
        self,
        *,
        agent_id: str,
        rows: list[Any],
        block_mutations: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        shared_by_name = {row.name: row for row in rows if row.owner_agent_id is None}
        owned_by_name = {row.name: row for row in rows if row.owner_agent_id == agent_id}
        materialized: list[dict[str, Any]] = []
        for mutation in block_mutations:
            action = mutation.get("action")
            if action == "reset":
                materialized.append(dict(mutation))
                continue
            if action not in {"create", "update", "upsert"}:
                raise ValueError(f"Unsupported prompt block mutation action {action!r}")
            block_id = mutation["block_id"]
            base = owned_by_name.get(block_id) or shared_by_name.get(block_id)
            registration = prompt_block_registry.get_block(block_id)
            if action == "create" and (base is not None or registration is not None):
                raise ValueError(f"Prompt block {block_id!r} already exists")
            if action == "update" and base is None and registration is None:
                raise ValueError(f"Prompt block {block_id!r} does not exist")
            if registration is not None and not registration.configurable:
                raise ValueError(f"Prompt block {block_id!r} is managed and cannot be edited")
            requested_type = mutation.get("block_type")
            if requested_type is not None and requested_type not in {"static", "dynamic"}:
                raise ValueError(f"Unsupported prompt block type {requested_type!r}")
            if base is not None and requested_type is not None and requested_type != base.type:
                raise ValueError(f"Prompt block {block_id!r} cannot change block type")
            if action == "create" and requested_type is None:
                raise ValueError(f"Prompt block {block_id!r} create requires block_type")
            block_type = (
                base.type
                if base is not None
                else requested_type
                if requested_type is not None
                else registration.block_type
                if registration is not None
                else "static"
            )
            default_scope = (
                base.scope if base is not None else registration.scope if registration is not None else "conversation"
            )
            default_message = (
                base.message
                if base is not None
                else registration.message
                if registration is not None
                else default_prompt_block_message(default_scope)
            )
            default_mode = (
                base.mode
                if base is not None
                else registration.mode
                if registration is not None
                else default_prompt_block_mode(default_scope)
            )
            placement_updates = {
                key: value
                for key, value in mutation.items()
                if key in {"message", "mode", "scope"} and value is not None
            }
            placement = resolve_prompt_block_placement(
                block_name=block_id,
                updates=placement_updates,
                default_message=default_message,
                default_mode=default_mode,
                default_scope=default_scope,
            )
            body = mutation.get("body")
            if body is None:
                if base is None or not isinstance(base.body, str):
                    raise ValueError(f"Prompt block {block_id!r} body is required for a new block")
                body = base.body
            if block_type == "dynamic":
                validate_user_prompt_template(body)

            default_description = (
                base.description if base is not None else registration.description if registration is not None else ""
            )
            default_tags = (
                list(base.tags) if base is not None else list(registration.tags) if registration is not None else []
            )
            default_order = base.order if base is not None else registration.order if registration is not None else None
            default_ttl = base.ttl if base is not None else registration.ttl if registration is not None else None
            default_enabled = (
                base.enabled if base is not None else registration.enabled if registration is not None else True
            )
            materialized_mutation = {
                "action": "upsert",
                "block_id": block_id,
                "expected_revision": mutation.get("expected_revision"),
                "body": body,
                "description": (
                    default_description if mutation.get("description") is None else mutation["description"]
                ),
                "message": placement.message,
                "type": block_type,
                "mode": placement.mode,
                "scope": placement.scope,
                "tags": default_tags if mutation.get("tags") is None else mutation["tags"],
                "order": default_order if mutation.get("order") is None else mutation["order"],
                "ttl": default_ttl,
                "enabled": default_enabled if mutation.get("enabled") is None else mutation["enabled"],
            }
            materialized.append(materialized_mutation)
        return materialized

    async def reset_tenant_prompt_config(
        self,
        *,
        agent_id: str,
        default_block_ids: list[str],
        actor_user_id: str,
        expected_revision: int | None,
    ) -> PromptConfigData:
        db = await get_database()
        owned_rows = [
            row for row in await db.list_prompt_blocks(include_all_owned=True) if row.owner_agent_id == agent_id
        ]
        reset_mutations = [
            {
                "action": "reset",
                "block_id": row.name,
                "expected_revision": row.revision,
            }
            for row in owned_rows
        ]
        validated_block_ids = validate_prompt_block_ids(default_block_ids, field_name="block_ids")
        try:
            persisted = await db.publish_tenant_prompt_config(
                agent_id=agent_id,
                block_ids=validated_block_ids,
                custom_instructions=None,
                actor_user_id=actor_user_id,
                expected_revision=expected_revision,
                block_mutations=reset_mutations,
                configuration_source="system_default",
                db_backed_block_ids=_db_backed_block_ids(validated_block_ids),
            )
        except PromptRevisionConflict as exc:
            raise PromptConfigRevisionConflict.from_db_conflict(exc) from exc
        await self.invalidate_prompt_config_cache()
        tenant = get_current_tenant()
        if reset_mutations and isinstance(tenant, str) and tenant:
            await invalidate_db_prompt_block_rows_cache(tenant)
            for mutation in reset_mutations:
                invalidate_prompt_block_cache(mutation["block_id"], tenant_id=tenant)
        return persisted

    async def invalidate_prompt_config_cache(self) -> None:
        tenant = get_current_tenant()
        if not isinstance(tenant, str) or not tenant:
            return
        await _prompt_config_cache.delete(tenant)
        await _prompt_config_cache.delete_prefix(f"{tenant}:")

    def to_runtime_config(self, config: PromptConfigData) -> dict[str, Any]:
        return {
            "block_ids": validate_prompt_block_ids(config.block_ids, field_name="block_ids"),
            "custom_instructions": config.custom_instructions,
            "last_updated": config.updated_at.isoformat(),
            "configuration_source": config.configuration_source,
            "revision": config.revision,
        }


_prompt_config_service: PromptConfigService | None = None


async def get_prompt_config_service() -> PromptConfigService:
    global _prompt_config_service
    if _prompt_config_service is None:
        _prompt_config_service = PromptConfigService()
    return _prompt_config_service


def _db_backed_block_ids(block_ids: list[str]) -> list[str]:
    """Composition ids without a code registration; they must resolve to active block rows."""
    return [block_id for block_id in block_ids if prompt_block_registry.get_block(block_id) is None]


class PromptConfigRevisionConflict(RuntimeError):
    def __init__(
        self,
        current_revision: int | None,
        *,
        resource_id: str | None = None,
        last_updated: datetime | None = None,
        updated_by: str | None = None,
    ) -> None:
        super().__init__("Prompt configuration revision conflict")
        self.current_revision = current_revision
        self.resource_id = resource_id
        self.last_updated = last_updated
        self.updated_by = updated_by

    @classmethod
    def from_db_conflict(cls, exc: PromptRevisionConflict) -> PromptConfigRevisionConflict:
        return cls(
            exc.current_revision,
            resource_id=exc.resource_id,
            last_updated=exc.last_updated,
            updated_by=exc.updated_by,
        )
