"""
Service for persisted per-agent prompt assembly config.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Literal, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.audit.catalog_audit_service import record_catalog_mutation
from agentflow_core.catalog_scope_policy import catalog_creation_owner, catalog_owner_reader
from agentflow_core.database.admission_retry import retrying_admission_active
from agentflow_core.database.base import (
    PromptBlockDefinition,
    PromptBlockShadowMutation,
    PromptConfigData,
    PromptRevisionConflict,
)
from agentflow_core.database.connection import get_current_tenant, get_database
from agentflow_core.database.prompt_store import PromptAudit, PromptStore
from agentflow_core.execution_contract import ExecutionType
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.prompts.block_registry import (
    invalidate_prompt_block_cache,
    prompt_block_registry,
    resolve_prompt_block_placement,
)
from agentflow_core.prompts.catalog import build_agent_prompt_block_catalog, project_prompt_block_ids
from agentflow_core.prompts.user_templates import validate_user_prompt_template
from agentflow_core.utils.prompt_validation import (
    default_prompt_block_message,
    default_prompt_block_mode,
    validate_prompt_block_ids,
)

PROMPT_CONFIG_READ_TIMEOUT_SECONDS = 10.0
_RUNTIME_CONFIGURATION_SOURCES: dict[str, Literal["system", "user"]] = {
    "system_default": "system",
    "tenant_custom": "user",
    "user_override": "user",
}


class RuntimePromptConfig(TypedDict):
    """The effective prompt config one agent runs with."""

    block_ids: list[str]
    last_updated: str
    configuration_source: Literal["system", "user"]
    revision: int


def require_prompt_cache_tenant_name() -> str:
    tenant_name = get_current_tenant()
    if tenant_name is None:
        raise RuntimeError("Prompt block cache invalidation requires an active tenant context")
    return tenant_name


async def invalidate_prompt_block_caches(block_ids: set[str], *, tenant_name: str) -> None:
    if not block_ids:
        return
    for block_id in block_ids:
        invalidate_prompt_block_cache(block_id, tenant_id=tenant_name)


class PromptConfigService:
    """Owns prompt config persistence and runtime precedence resolution."""

    async def get_effective_prompt_config(self, *, agent_id: str, user_id: str) -> Mapping[str, Any] | None:
        configs = await self.list_effective_prompt_configs(user_id=user_id)
        return configs.get(agent_id)

    async def list_effective_prompt_configs(self, *, user_id: str | None = None) -> dict[str, RuntimePromptConfig]:
        try:
            # Work that waits out admission refusals is bounded by its own retry budget, not by this read limit.
            async with asyncio.timeout(None if retrying_admission_active() else PROMPT_CONFIG_READ_TIMEOUT_SECONDS):
                db = await get_database()
                configs = await PromptStore(db).list_prompt_configs_with_defaults(user_id)
        except TimeoutError as exc:
            raise PromptConfigReadTimeout from exc
        resolved: dict[str, RuntimePromptConfig] = {
            config.agent_id: self.to_runtime_config(config) for config in configs if config.user_id is None
        }
        for config in configs:
            if config.user_id is None:
                continue
            resolved[config.agent_id] = self.to_runtime_config(config)
        return resolved

    async def get_tenant_prompt_config(self, *, agent_id: str) -> PromptConfigData | None:
        db = await get_database()
        return await PromptStore(db).get_prompt_config(agent_id, None)

    async def publish_tenant_prompt_config(
        self,
        *,
        agent_id: str,
        agent_name: str,
        role: ExecutionType | str,
        block_ids: list[str],
        actor_user_id: str,
        expected_revision: int,
        block_mutations: Sequence[Mapping[str, Any]],
        audit_principal: AuthenticatedPrincipal | None = None,
    ) -> PromptConfigData:
        """Publish a tenant-default prompt config."""
        tenant_name = require_prompt_cache_tenant_name()
        db = await get_database()
        rows = await PromptStore(db).list_prompt_blocks(agent_name=agent_name, owner_agent_id=agent_id)
        materialized = self._materialize_block_mutations(
            agent_id=agent_id,
            agent_name=agent_name,
            role=role,
            rows=rows,
            block_mutations=block_mutations,
        )
        validated_block_ids = validate_prompt_block_ids(block_ids, field_name="block_ids")
        projected = self._project_prompt_rows(agent_id=agent_id, rows=rows, materialized=materialized)
        catalog = build_agent_prompt_block_catalog(
            agent_name=agent_name, owner_agent_id=agent_id, role=role, db_prompt_blocks=projected
        )
        # Validate the complete prospective composition before either definitions or selection are saved.
        project_prompt_block_ids(catalog, validated_block_ids)
        try:
            persisted = await PromptStore(db).publish_tenant_prompt_config(
                agent_id=agent_id,
                agent_name=agent_name,
                block_ids=validated_block_ids,
                actor_user_id=actor_user_id,
                audit=PromptAudit(audit_principal, record_catalog_mutation) if audit_principal is not None else None,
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
        role: ExecutionType | str | None,
        block_ids: list[str],
        block_mutations: Sequence[Mapping[str, Any]],
        session: AsyncSession | None = None,
    ) -> tuple[dict[str, list[str]], list[PromptBlockDefinition]]:
        """Apply one unpublished Prompt Builder draft entirely in memory."""
        db = await get_database()
        rows = await PromptStore(db).list_prompt_blocks(agent_name=agent_name, owner_agent_id=agent_id, session=session)
        materialized = self._materialize_block_mutations(
            agent_id=agent_id,
            agent_name=agent_name,
            role=role,
            rows=rows,
            block_mutations=block_mutations,
        )
        projected = self._project_prompt_rows(agent_id=agent_id, rows=rows, materialized=materialized)
        return (
            {
                "block_ids": validate_prompt_block_ids(block_ids, field_name="block_ids"),
            },
            projected,
        )

    @staticmethod
    def _project_prompt_rows(
        *, agent_id: str, rows: Sequence[PromptBlockDefinition], materialized: list[PromptBlockShadowMutation]
    ) -> list[PromptBlockDefinition]:
        drafted = {mutation["block_id"] for mutation in materialized}
        can_read = catalog_owner_reader()
        projected: list[PromptBlockDefinition] = [
            row
            for row in rows
            if can_read(row.owner_scope) and not (row.name in drafted and row.owner_agent_id == agent_id)
        ]
        projected.extend(
            PromptBlockDefinition(
                name=mutation["block_id"],
                description=mutation["description"],
                message=mutation["message"],
                type=mutation["type"],
                mode=mutation["mode"],
                scope=mutation["scope"],
                tags=mutation["tags"],
                order=mutation["order"],
                ttl=mutation["ttl"],
                agents=[],
                owner_agent_id=agent_id,
                owner_scope=mutation["owner_scope"],
                body=mutation["body"],
                available=mutation["available"],
                revision=mutation["expected_revision"] if mutation["expected_revision"] is not None else 1,
            )
            for mutation in materialized
        )
        return projected

    def _materialize_block_mutations(
        self,
        *,
        agent_id: str,
        agent_name: str,
        role: ExecutionType | str | None,
        rows: list[Any],
        block_mutations: Sequence[Mapping[str, Any]],
    ) -> list[PromptBlockShadowMutation]:
        can_read = catalog_owner_reader()
        rows = [row for row in rows if can_read(row.owner_scope)]
        shared_by_name = {row.name: row for row in rows if row.owner_agent_id is None}
        owned_by_name = {row.name: row for row in rows if row.owner_agent_id == agent_id}
        registrations_by_name = {
            registration.name: registration for registration in prompt_block_registry.list(agent_name, role=role)
        }
        materialized: list[PromptBlockShadowMutation] = []
        for mutation in block_mutations:
            action = mutation.get("action")
            if action == "reset":
                block_id = mutation["block_id"]
                owned = owned_by_name.get(block_id)
                shared = shared_by_name.get(block_id)
                registration = registrations_by_name.get(block_id)
                if owned is None:
                    raise ValueError(f"Prompt block {block_id!r} has no agent override to reset")
                if shared is not None:
                    baseline, block_type, body = shared, shared.type, shared.body
                elif registration is not None:
                    baseline, block_type, body = registration, registration.block_type, registration.content
                else:
                    raise ValueError(f"Prompt block {block_id!r} has no shared baseline")
                if block_type == "static" and not isinstance(body, str):
                    raise ValueError(f"Prompt block {block_id!r} shared baseline has no body")
                if block_type == "dynamic" and isinstance(body, str):
                    validate_user_prompt_template(body)
                baseline_placement = resolve_prompt_block_placement(
                    block_name=block_id,
                    default_message=baseline.message,
                    default_mode=baseline.mode,
                    default_scope=baseline.scope,
                )
                reset_mutation: PromptBlockShadowMutation = {
                    "action": "upsert",
                    "owner_scope": owned.owner_scope,
                    "block_id": block_id,
                    "expected_revision": mutation.get("expected_revision"),
                    "body": body,
                    "description": baseline.description,
                    "message": baseline_placement.message,
                    "type": block_type,
                    "mode": baseline_placement.mode,
                    "scope": baseline_placement.scope,
                    "tags": list(baseline.tags),
                    "order": baseline.order,
                    "ttl": baseline.ttl,
                    "available": shared.available if shared is not None else True,
                }
                materialized.append(reset_mutation)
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
            if base is not None:
                default_scope, default_message, default_mode = base.scope, base.message, base.mode
            elif registration is not None:
                default_scope, default_message, default_mode = (
                    registration.scope,
                    registration.message,
                    registration.mode,
                )
            else:
                default_scope = "conversation"
                default_message = default_prompt_block_message(default_scope)
                default_mode = default_prompt_block_mode(default_scope)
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
            default_available = base.available if base is not None else True
            materialized_mutation: PromptBlockShadowMutation = {
                "action": "upsert",
                "owner_scope": base.owner_scope
                if base is not None and base.owner_agent_id is not None
                else catalog_creation_owner(),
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
                "available": default_available if mutation.get("available") is None else mutation["available"],
            }
            materialized.append(materialized_mutation)
        return materialized

    def to_runtime_config(self, config: PromptConfigData) -> RuntimePromptConfig:
        return {
            "block_ids": validate_prompt_block_ids(config.block_ids, field_name="block_ids"),
            "last_updated": config.updated_at.isoformat(),
            "configuration_source": _RUNTIME_CONFIGURATION_SOURCES[config.configuration_source],
            "revision": config.revision,
        }


# Stateless; one instance serves the process.
_prompt_config_service = PromptConfigService()


async def get_prompt_config_service() -> PromptConfigService:
    return _prompt_config_service


def _db_backed_block_ids(
    block_ids: list[str],
    *,
    agent_name: str,
    role: ExecutionType | str,
) -> list[str]:
    """Composition ids without a registration for this agent."""
    registered = {registration.name for registration in prompt_block_registry.list(agent_name, role=role)}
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
