"""Validate and persist scoped resource bindings in an existing transaction."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert

from agentflow_core.catalog_ownership import CatalogOwnershipUnavailable, require_catalog_writes_available
from agentflow_core.database.closed_vocabularies import SCOPED_RESOURCE_TYPE_VALUES
from agentflow_core.database.migration_models import Agent, ArtifactModel, ScopedResourceBindingModel, SkillModel
from agentflow_core.execution.runtime_sessions import revoke_runtime_snapshots_for_scope_in_session
from agentflow_core.plugins.contracts import ScopeRef, ScopeWriteRequest
from agentflow_core.plugins.scope_lifecycle import validate_scope_writes_in_session
from agentflow_core.scoping._scoped_storage_common import (
    validate_json_object,
    validate_key,
    validate_required_string,
    validate_string_list,
)
from agentflow_core.security.redaction import is_sensitive_key
from agentflow_core.utils.json_types import JsonObject

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


SCOPED_RESOURCE_BINDING_ACTIONS = frozenset({"add", "remove", "override"})
SCOPED_RESOURCE_BINDING_ACTION_ALIASES = {
    "include": "add",
    "enable": "add",
    "exclude": "remove",
    "disable": "remove",
    "replace": "override",
}


async def _guard_unclassified_creation_receipts(session, conditions, resource_type: str | None) -> None:
    """Resetting availability must not erase the only durable ownership evidence.

    Legacy definitions may still derive ownership from creation receipts.
    Availability changes must preserve that evidence until a durable owner exists.
    """
    if resource_type is not None and resource_type not in {"skill", "artifact_type"}:
        return
    await require_catalog_writes_available(session)
    binding = ScopedResourceBindingModel
    pending = sa.or_(
        sa.and_(
            binding.resource_type == "skill",
            sa.exists().where(SkillModel.id.cast(sa.Text) == binding.resource_id, SkillModel.owner_scope.is_(None)),
        ),
        sa.and_(
            binding.resource_type == "artifact_type",
            sa.exists().where(
                ArtifactModel.id.cast(sa.Text) == binding.resource_id, ArtifactModel.owner_scope.is_(None)
            ),
        ),
    )
    statement = (
        sa.select(binding.id)
        .where(*conditions, binding.binding_document.contains({"scoped_creation": True}), pending)
        .limit(1)
    )
    if (await session.execute(statement)).scalar_one_or_none() is not None:
        raise CatalogOwnershipUnavailable


def _reject_sensitive_binding_fields(value: Any, *, path: str = "binding_document") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            key_text = str(key)
            field_path = f"{path}.{key_text}"
            if is_sensitive_key(key):
                raise ValueError(
                    f"{field_path} is secret-bearing; scoped bindings may contain credential references, not secrets"
                )
            _reject_sensitive_binding_fields(item, path=field_path)
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _reject_sensitive_binding_fields(item, path=f"{path}[{index}]")


@dataclass(frozen=True, slots=True)
class ScopedResourceBinding:
    id: str | None
    provider: str
    scope_type: str
    scope_id: str
    resource_type: str
    resource_id: str
    binding_action: str
    binding_document: dict[str, Any]
    inheritance_policy: str
    included_external_scope_ids: list[str]
    excluded_external_scope_ids: list[str]
    created_at: datetime | None
    updated_at: datetime | None


def _binding_from_model(row: ScopedResourceBindingModel) -> ScopedResourceBinding:
    return ScopedResourceBinding(
        id=str(row.id) if row.id is not None else None,
        provider=row.provider,
        scope_type=row.scope_type,
        scope_id=row.scope_id,
        resource_type=row.resource_type,
        resource_id=row.resource_id,
        binding_action=getattr(row, "binding_action", "add") or "add",
        binding_document=dict(getattr(row, "binding_document", None) or {}),
        inheritance_policy=row.inheritance_policy,
        included_external_scope_ids=list(row.included_external_scope_ids or []),
        excluded_external_scope_ids=list(row.excluded_external_scope_ids or []),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def delete_agent_bindings_in_session(session: AsyncSession, agent_id: str) -> None:
    """Remove both agent roles in the tenant transaction that deleted the agent."""
    binding = ScopedResourceBindingModel
    scopes = await session.execute(
        sa.delete(binding)
        .where(binding.resource_type.in_(("agent", "sub_agent")), binding.resource_id == agent_id)
        .returning(binding.provider, binding.scope_type, binding.scope_id)
    )
    for provider, scope_type, scope_id in sorted(set(scopes.all())):
        await revoke_runtime_snapshots_for_scope_in_session(
            session, provider=provider, scope_type=scope_type, scope_id=scope_id
        )


async def upsert_scoped_resource_binding_in_session(
    session: Any,
    *,
    provider: str,
    scope_type: str,
    scope_id: str,
    resource_type: str,
    resource_id: str,
    binding_action: str = "add",
    binding_document: JsonObject | None = None,
    inheritance_policy: str = "inherit",
    included_external_scope_ids: Sequence[object] | None = None,
    excluded_external_scope_ids: Sequence[object] | None = None,
) -> ScopedResourceBinding:
    """Upsert a binding, retaining guards for its references and any catalog creation owner."""
    provider = validate_key(provider, "provider")
    scope_type = validate_key(scope_type, "scope_type")
    scope_id = validate_required_string(scope_id, "scope_id")
    resource_type = validate_key(resource_type, "resource_type")
    if resource_type not in SCOPED_RESOURCE_TYPE_VALUES:
        raise ValueError(f"resource_type must be one of: {', '.join(SCOPED_RESOURCE_TYPE_VALUES)}")
    resource_id = validate_required_string(resource_id, "resource_id")
    binding_action = validate_key(binding_action, "binding_action", max_length=32)
    binding_action = SCOPED_RESOURCE_BINDING_ACTION_ALIASES.get(binding_action, binding_action)
    if binding_action not in SCOPED_RESOURCE_BINDING_ACTIONS:
        allowed = ", ".join(sorted(SCOPED_RESOURCE_BINDING_ACTIONS))
        raise ValueError(f"binding_action must be one of: {allowed}")
    binding_document = {} if binding_document is None else validate_json_object(binding_document, "binding_document")
    _reject_sensitive_binding_fields(binding_document)
    if resource_type in {"agent", "sub_agent"} and (
        binding_document.get("scoped_creation") is True or "scoped_creation_scope_id" in binding_document
    ):
        # Serialize scope setup with deletion, including a late retry of the ancestor suppression step.
        agent = await session.scalar(sa.select(Agent.id).where(Agent.id == resource_id).with_for_update(read=True))
        if agent is None:
            raise ValueError("Agent no longer exists")
    inheritance_policy = validate_key(inheritance_policy, "inheritance_policy")
    included_external_scope_ids = validate_string_list(included_external_scope_ids, "included_external_scope_ids")
    excluded_external_scope_ids = validate_string_list(excluded_external_scope_ids, "excluded_external_scope_ids")
    overlap = set(included_external_scope_ids) & set(excluded_external_scope_ids)
    if overlap:
        overlapping_ids = ", ".join(sorted(overlap))
        raise ValueError(f"external scope ids cannot be both included and excluded: {overlapping_ids}")

    requests = [
        ScopeWriteRequest(
            scope=ScopeRef(provider=provider, scope_type=scope_type, scope_id=scope_id),
            related_scope_ids=tuple(included_external_scope_ids + excluded_external_scope_ids),
        )
    ]
    if resource_type in {"skill", "artifact_type"} and binding_document.get("scoped_creation") is True:
        requests.append(
            ScopeWriteRequest(
                scope=ScopeRef.model_validate(
                    {
                        "provider": provider,
                        "scope_type": binding_document.get("scoped_creation_scope_type"),
                        "scope_id": binding_document.get("scoped_creation_scope_id"),
                    }
                )
            )
        )
    await validate_scope_writes_in_session(session, requests)
    insert_stmt = pg_insert(ScopedResourceBindingModel).values(
        provider=provider,
        scope_type=scope_type,
        scope_id=scope_id,
        resource_type=resource_type,
        resource_id=resource_id,
        binding_action=binding_action,
        binding_document=binding_document,
        inheritance_policy=inheritance_policy,
        included_external_scope_ids=included_external_scope_ids,
        excluded_external_scope_ids=excluded_external_scope_ids,
    )
    stmt = insert_stmt.on_conflict_do_update(
        index_elements=["provider", "scope_type", "scope_id", "resource_type", "resource_id"],
        set_={
            "binding_action": insert_stmt.excluded.binding_action,
            "binding_document": insert_stmt.excluded.binding_document,
            "inheritance_policy": insert_stmt.excluded.inheritance_policy,
            "included_external_scope_ids": insert_stmt.excluded.included_external_scope_ids,
            "excluded_external_scope_ids": insert_stmt.excluded.excluded_external_scope_ids,
            "updated_at": sa.func.now(),
        },
    ).returning(ScopedResourceBindingModel)
    result = await session.execute(stmt)
    row = result.scalar_one()
    await revoke_runtime_snapshots_for_scope_in_session(
        session,
        provider=provider,
        scope_type=scope_type,
        scope_id=scope_id,
    )
    return _binding_from_model(row)
