"""Generic provider-scoped resource binding storage."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

import sqlalchemy as sa

from agentflow_core.database.migration_models import ScopedResourceBindingModel
from agentflow_core.execution.runtime_sessions import revoke_runtime_snapshots_for_scope_in_session
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.scoping._scoped_storage_common import (
    DatabaseProvider,
    default_database_provider,
    validate_json_object,
    validate_key,
    validate_required_string,
    validate_scope_path,
)
from agentflow_core.scoping.resource_binding_writes import (
    ScopedResourceBinding,
    _binding_from_model,
    _guard_unclassified_creation_receipts,
    upsert_scoped_resource_binding_in_session,
)
from agentflow_core.utils.db_session import session_scope, write_scope
from agentflow_core.utils.json_types import JsonObject

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


class ScopedResourceBindingService:
    """Persistence for provider-agnostic scoped resource bindings."""

    def __init__(self, database_provider: DatabaseProvider = default_database_provider) -> None:
        self._database_provider = database_provider

    async def upsert_binding(
        self,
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
        session: AsyncSession | None = None,
    ) -> ScopedResourceBinding:
        provider = validate_key(provider, "provider")
        scope_type = validate_key(scope_type, "scope_type")
        scope_id = validate_required_string(scope_id, "scope_id")
        resource_type = validate_key(resource_type, "resource_type")
        resource_id = validate_required_string(resource_id, "resource_id")
        binding_document = (
            {} if binding_document is None else validate_json_object(binding_document, "binding_document")
        )
        if (
            resource_type in {"skill", "artifact_type"}
            and {"scoped_creation", "scoped_creation_scope_type", "scoped_creation_scope_id"} & binding_document.keys()
        ):
            raise ValueError("Catalog creation ownership receipts are internal and immutable.")
        db = await self._database_provider()
        async with write_scope(db, session) as session:
            await _guard_unclassified_creation_receipts(
                session,
                [
                    ScopedResourceBindingModel.provider == provider,
                    ScopedResourceBindingModel.scope_type == scope_type,
                    ScopedResourceBindingModel.scope_id == scope_id,
                    ScopedResourceBindingModel.resource_type == resource_type,
                    ScopedResourceBindingModel.resource_id == resource_id,
                ],
                resource_type,
            )
            binding = await upsert_scoped_resource_binding_in_session(
                session,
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
            return binding

    async def get_binding(
        self,
        *,
        provider: str,
        scope_type: str,
        scope_id: str,
        resource_type: str,
        resource_id: str,
        session: AsyncSession | None = None,
    ) -> ScopedResourceBinding | None:
        provider = validate_key(provider, "provider")
        scope_type = validate_key(scope_type, "scope_type")
        scope_id = validate_required_string(scope_id, "scope_id")
        resource_type = validate_key(resource_type, "resource_type")
        resource_id = validate_required_string(resource_id, "resource_id")

        db = await self._database_provider()
        async with session_scope(db, session) as read_session:
            result = await read_session.execute(
                sa.select(ScopedResourceBindingModel).where(
                    ScopedResourceBindingModel.provider == provider,
                    ScopedResourceBindingModel.scope_type == scope_type,
                    ScopedResourceBindingModel.scope_id == scope_id,
                    ScopedResourceBindingModel.resource_type == resource_type,
                    ScopedResourceBindingModel.resource_id == resource_id,
                )
            )
            row = result.scalar_one_or_none()
            return _binding_from_model(row) if row is not None else None

    async def list_bindings(
        self,
        *,
        provider: str | None = None,
        scope_type: str | None = None,
        scope_id: str | None = None,
        resource_type: str | None = None,
        resource_id: str | None = None,
        session: AsyncSession | None = None,
    ) -> list[ScopedResourceBinding]:
        conditions = []
        if provider is not None:
            conditions.append(ScopedResourceBindingModel.provider == validate_key(provider, "provider"))
        if scope_type is not None:
            conditions.append(ScopedResourceBindingModel.scope_type == validate_key(scope_type, "scope_type"))
        if scope_id is not None:
            conditions.append(ScopedResourceBindingModel.scope_id == validate_required_string(scope_id, "scope_id"))
        if resource_type is not None:
            conditions.append(ScopedResourceBindingModel.resource_type == validate_key(resource_type, "resource_type"))
        if resource_id is not None:
            conditions.append(
                ScopedResourceBindingModel.resource_id == validate_required_string(resource_id, "resource_id")
            )

        stmt = sa.select(ScopedResourceBindingModel)
        if conditions:
            stmt = stmt.where(*conditions)
        stmt = stmt.order_by(
            ScopedResourceBindingModel.provider,
            ScopedResourceBindingModel.scope_type,
            ScopedResourceBindingModel.scope_id,
            ScopedResourceBindingModel.resource_type,
            ScopedResourceBindingModel.resource_id,
        )

        db = await self._database_provider()
        async with session_scope(db, session) as read_session:
            result = await read_session.execute(stmt)
            return [_binding_from_model(row) for row in result.scalars().all()]

    async def list_bindings_for_path(
        self,
        *,
        provider: str,
        path: list[ScopeRef] | tuple[ScopeRef, ...],
        resource_type: str | None = None,
        session: AsyncSession | None = None,
    ) -> list[ScopedResourceBinding]:
        provider = validate_key(provider, "provider")
        normalized_path = validate_scope_path(provider=provider, path=path)
        if not normalized_path:
            return []

        scope_keys = [(scope.scope_type, scope.scope_id) for scope in normalized_path]
        conditions = [
            ScopedResourceBindingModel.provider == provider,
            sa.tuple_(ScopedResourceBindingModel.scope_type, ScopedResourceBindingModel.scope_id).in_(scope_keys),
        ]
        if resource_type is not None:
            conditions.append(ScopedResourceBindingModel.resource_type == validate_key(resource_type, "resource_type"))

        stmt = (
            sa.select(ScopedResourceBindingModel)
            .where(*conditions)
            .order_by(
                ScopedResourceBindingModel.resource_type,
                ScopedResourceBindingModel.resource_id,
            )
        )

        db = await self._database_provider()
        async with session_scope(db, session) as read_session:
            result = await read_session.execute(stmt)
            rows_by_scope: dict[tuple[str, str], list[ScopedResourceBinding]] = {key: [] for key in scope_keys}
            for row in result.scalars().all():
                rows_by_scope[(row.scope_type, row.scope_id)].append(_binding_from_model(row))

        return [binding for key in scope_keys for binding in rows_by_scope.get(key, [])]

    async def delete_binding(
        self,
        *,
        provider: str,
        scope_type: str,
        scope_id: str,
        resource_type: str,
        resource_id: str,
        session: AsyncSession | None = None,
    ) -> bool:
        provider = validate_key(provider, "provider")
        scope_type = validate_key(scope_type, "scope_type")
        scope_id = validate_required_string(scope_id, "scope_id")
        resource_type = validate_key(resource_type, "resource_type")
        resource_id = validate_required_string(resource_id, "resource_id")

        conditions = [
            ScopedResourceBindingModel.provider == provider,
            ScopedResourceBindingModel.scope_type == scope_type,
            ScopedResourceBindingModel.scope_id == scope_id,
            ScopedResourceBindingModel.resource_type == resource_type,
            ScopedResourceBindingModel.resource_id == resource_id,
        ]
        stmt = sa.delete(ScopedResourceBindingModel).where(*conditions).returning(ScopedResourceBindingModel.id)

        db = await self._database_provider()
        async with write_scope(db, session) as session:
            await _guard_unclassified_creation_receipts(session, conditions, resource_type)
            result = await session.execute(stmt)
            deleted_id = result.scalar_one_or_none()
            if deleted_id is not None:
                await revoke_runtime_snapshots_for_scope_in_session(
                    session,
                    provider=provider,
                    scope_type=scope_type,
                    scope_id=scope_id,
                )
            return deleted_id is not None

    async def clear_scope_bindings(
        self,
        *,
        provider: str,
        scope_type: str,
        scope_id: str,
        resource_type: str | None = None,
        session: AsyncSession | None = None,
    ) -> int:
        provider = validate_key(provider, "provider")
        scope_type = validate_key(scope_type, "scope_type")
        scope_id = validate_required_string(scope_id, "scope_id")

        conditions = [
            ScopedResourceBindingModel.provider == provider,
            ScopedResourceBindingModel.scope_type == scope_type,
            ScopedResourceBindingModel.scope_id == scope_id,
        ]
        if resource_type is not None:
            resource_type = validate_key(resource_type, "resource_type")
            conditions.append(ScopedResourceBindingModel.resource_type == resource_type)

        stmt = sa.delete(ScopedResourceBindingModel).where(*conditions).returning(ScopedResourceBindingModel.id)

        db = await self._database_provider()
        async with write_scope(db, session) as session:
            await _guard_unclassified_creation_receipts(session, conditions, resource_type)
            result = await session.execute(stmt)
            deleted_ids = result.scalars().all()
            if deleted_ids:
                await revoke_runtime_snapshots_for_scope_in_session(
                    session,
                    provider=provider,
                    scope_type=scope_type,
                    scope_id=scope_id,
                )
            return len(deleted_ids)
