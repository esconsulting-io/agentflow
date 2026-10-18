"""
Service for persisted per-agent prompt assembly config.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Literal
import uuid

from framework.database.base import PromptConfigData, PromptRevisionConflict
from framework.database.connection import get_current_tenant, get_database
from framework.models.enums import ExecutionType
from framework.prompts.block_registry import (
    default_prompt_block_message,
    default_prompt_block_mode,
    invalidate_prompt_block_cache,
    prompt_block_registry,
    resolve_prompt_block_placement,
)
from framework.prompts.catalog import PromptBlockSnapshot
from framework.prompts.configuration import (
    validate_prompt_block_ids,
    validate_prompt_custom_instructions,
)
from framework.prompts.db_blocks import invalidate_db_prompt_block_rows_cache, prompt_block_data_to_dict
from framework.prompts.scope_policy import can_read_prompt_block, selected_block_owner
from framework.prompts.user_templates import validate_user_prompt_template

_PROMPT_CONFIG_READ_TIMEOUT_SECONDS = 10.0
_RUNTIME_CONFIGURATION_SOURCES: dict[str, Literal["system", "user"]] = {
    "system_default": "system",
    "tenant_custom": "user",
    "user_override": "user",
}


def require_prompt_cache_tenant_name() -> str:
    tenant_name = get_current_tenant()
    if tenant_name is None:
        raise RuntimeError("Prompt block cache invalidation requires an active tenant context")
    return tenant_name


async def invalidate_prompt_block_caches(block_ids: set[str], *, tenant_name: str) -> None:
    if not block_ids:
        return
    await invalidate_db_prompt_block_rows_cache(tenant_name)
    for block_id in block_ids:
        invalidate_prompt_block_cache(block_id, tenant_id=tenant_name)


class PromptConfigService:
    """Owns prompt config persistence and runtime precedence resolution."""

    async def get_effective_prompt_config(self, *, agent_id: str, user_id: str) -> dict[str, Any] | None:
        configs = await self.list_effective_prompt_configs(user_id=user_id)
        return configs.get(agent_id)

    async def list_effective_prompt_configs(self, *, user_id: str | None = None) -> dict[str, dict[str, Any]]:
        try:
            async with asyncio.timeout(_PROMPT_CONFIG_READ_TIMEOUT_SECONDS):
                db = await get_database()
                configs = await db.list_prompt_configs_with_defaults(user_id)
        except TimeoutError as exc:
            raise PromptConfigReadTimeout from exc
        resolved: dict[str, dict[str, Any]] = {
            config.agent_id: self.to_runtime_config(config) for config in configs if config.user_id is None
        }
        for config in configs:
            if config.user_id is None:
                continue
            resolved[config.agent_id] = self.to_runtime_config(config)
        return resolved

    async def get_tenant_prompt_config(self, *, agent_id: str) -> PromptConfigData | None:
        db = await get_database()
        return await db.get_prompt_config(agent_id, None)

    async def publish_tenant_prompt_config(
        self,
        *,
        agent_id: str,
        agent_name: str,
        role: ExecutionType | str,
        block_ids: list[str],
        custom_instructions: str | None,
        actor_user_id: str,
        expected_revision: int,
        block_mutations: list[dict[str, Any]],
    ) -> PromptConfigData:
        """Publish a tenant-default prompt config."""
        tenant_name = require_prompt_cache_tenant_name()
        db = await get_database()
        rows = await db.list_prompt_blocks(agent_name=agent_name, owner_agent_id=agent_id)
        materialized = self._materialize_block_mutations(
            agent_id=agent_id,
            agent_name=agent_name,
            role=role,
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
                agent_name=agent_name,
                block_ids=validated_block_ids,
                custom_instructions=validated_custom_instructions,
                actor_user_id=actor_user_id,
                expected_revision=expected_revision,
                block_mutations=materialized,
                configuration_source="tenant_custom",
                db_backed_block_ids=_db_backed_block_ids(
                    validated_block_ids,
                    agent_name=agent_name,
                    role=role,
                ),
            )
        except PromptRevisionConflict as exc:
            raise PromptConfigRevisionConflict.from_db_conflict(exc) from exc
        await invalidate_prompt_block_caches(
            {mutation["block_id"] for mutation in materialized},
            tenant_name=tenant_name,
        )
        return persisted

    async def preview_tenant_prompt_state(
        self,
        *,
        agent_id: str,
        agent_name: str,
        role: ExecutionType | str,
        block_ids: list[str],
        custom_instructions: str | None,
        block_mutations: list[dict[str, Any]],
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Apply one unpublished Prompt Builder draft entirely in memory."""
        db = await get_database()
        rows = await db.list_prompt_blocks(agent_name=agent_name, owner_agent_id=agent_id)
        materialized = self._materialize_block_mutations(
            agent_id=agent_id,
            agent_name=agent_name,
            role=role,
            rows=rows,
            block_mutations=block_mutations,
        )
        projected = [
            prompt_block_data_to_dict(row, include_body=True)
            for row in rows
            if can_read_prompt_block({"owner_scope": row.owner_scope})
        ]
        now = datetime.now(timezone.utc).isoformat()
        for mutation in materialized:
            block_id = mutation["block_id"]
            projected = [
                row for row in projected if not (row["name"] == block_id and row["owner_agent_id"] == agent_id)
            ]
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
                    "owner_scope": mutation.get("owner_scope"),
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
        agent_name: str,
        role: ExecutionType | str,
        rows: list[Any],
        block_mutations: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        rows = [row for row in rows if can_read_prompt_block({"owner_scope": row.owner_scope})]
        shared_by_name = {row.name: row for row in rows if row.owner_agent_id is None}
        owned_by_name = {row.name: row for row in rows if row.owner_agent_id == agent_id}
        registrations_by_name = {
            registration.name: registration
            for registration in prompt_block_registry.list(
                agent_name,
                role=role,
                renderable_only=True,
            )
        }
        materialized: list[dict[str, Any]] = []
        for mutation in block_mutations:
            action = mutation.get("action")
            if action == "reset":
                block_id = mutation["block_id"]
                owned = owned_by_name.get(block_id)
                shared = shared_by_name.get(block_id)
                registration = registrations_by_name.get(block_id)
                if owned is None:
                    raise ValueError(f"Prompt block {block_id!r} has no agent override to reset")
                if shared is None and registration is None:
                    raise ValueError(f"Prompt block {block_id!r} has no shared baseline")
                baseline = shared or registration
                assert baseline is not None
                block_type = baseline.type if shared is not None else registration.block_type
                body = baseline.body if shared is not None else registration.content
                if block_type == "static" and not isinstance(body, str):
                    raise ValueError(f"Prompt block {block_id!r} shared baseline has no body")
                if block_type == "dynamic" and isinstance(body, str):
                    validate_user_prompt_template(body)
                materialized.append(
                    {
                        "action": "upsert",
                        **({"owner_scope": owned.owner_scope} if owned.owner_scope is not None else {}),
                        "block_id": block_id,
                        "expected_revision": mutation.get("expected_revision"),
                        "body": body,
                        "description": baseline.description,
                        "message": baseline.message,
                        "type": block_type,
                        "mode": baseline.mode,
                        "scope": baseline.scope,
                        "tags": list(baseline.tags),
                        "order": baseline.order,
                        "ttl": baseline.ttl,
                        "enabled": baseline.enabled,
                    }
                )
                continue
            if action not in {"create", "update"}:
                raise ValueError(f"Unsupported prompt block mutation action {action!r}")
            block_id = mutation["block_id"]
            base = owned_by_name.get(block_id) or shared_by_name.get(block_id)
            registration = registrations_by_name.get(block_id)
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
            if base is not None:
                block_type = base.type
            elif registration is not None:
                block_type = registration.block_type
            else:
                assert requested_type is not None
                block_type = requested_type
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
                "owner_scope": base.owner_scope
                if base is not None and base.owner_agent_id is not None
                else selected_block_owner(),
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
        agent_name: str,
        role: ExecutionType | str,
        default_block_ids: list[str],
        snapshot_blocks: list[PromptBlockSnapshot],
        actor_user_id: str,
        expected_revision: int,
    ) -> PromptConfigData:
        tenant_name = require_prompt_cache_tenant_name()
        db = await get_database()
        owned_rows = [
            row for row in await db.list_prompt_blocks(owner_agent_id=agent_id) if row.owner_agent_id == agent_id
        ]
        snapshots_by_name = {block["block_id"]: dict(block) for block in snapshot_blocks}
        owned_revisions = {row.name: row.revision for row in owned_rows}
        for block_id, snapshot in snapshots_by_name.items():
            snapshot["action"] = "upsert"
            if block_id in owned_revisions:
                snapshot["expected_revision"] = owned_revisions[block_id]
        mutations = list(snapshots_by_name.values())
        validated_block_ids = validate_prompt_block_ids(default_block_ids, field_name="block_ids")
        try:
            persisted = await db.publish_tenant_prompt_config(
                agent_id=agent_id,
                agent_name=agent_name,
                block_ids=validated_block_ids,
                custom_instructions=None,
                actor_user_id=actor_user_id,
                expected_revision=expected_revision,
                block_mutations=mutations,
                configuration_source="system_default",
                db_backed_block_ids=_db_backed_block_ids(
                    validated_block_ids,
                    agent_name=agent_name,
                    role=role,
                ),
            )
        except PromptRevisionConflict as exc:
            raise PromptConfigRevisionConflict.from_db_conflict(exc) from exc
        await invalidate_prompt_block_caches(
            {mutation["block_id"] for mutation in mutations},
            tenant_name=tenant_name,
        )
        return persisted

    def to_runtime_config(self, config: PromptConfigData) -> dict[str, Any]:
        return {
            "block_ids": validate_prompt_block_ids(config.block_ids, field_name="block_ids"),
            "custom_instructions": config.custom_instructions,
            "last_updated": config.updated_at.isoformat(),
            "configuration_source": _RUNTIME_CONFIGURATION_SOURCES[config.configuration_source],
            "revision": config.revision,
        }


_prompt_config_service: PromptConfigService | None = None


async def get_prompt_config_service() -> PromptConfigService:
    global _prompt_config_service
    if _prompt_config_service is None:
        _prompt_config_service = PromptConfigService()
    return _prompt_config_service


def _db_backed_block_ids(
    block_ids: list[str],
    *,
    agent_name: str,
    role: ExecutionType | str,
) -> list[str]:
    """Composition ids without a registration for this agent."""
    registered = {
        registration.name
        for registration in prompt_block_registry.list(
            agent_name,
            role=role,
            renderable_only=True,
        )
    }
    return [block_id for block_id in block_ids if block_id not in registered]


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


class PromptConfigReadTimeout(RuntimeError):
    """The authoritative prompt configuration could not be read in time."""

    def __init__(self) -> None:
        super().__init__("Prompt configuration read timed out")
