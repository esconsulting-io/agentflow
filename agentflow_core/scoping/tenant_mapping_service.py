"""Generic external-scope to AgentFlow tenant mappings."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert

from agentflow_core.database.connection import validate_tenant_name
from agentflow_core.database.migration_models import TenantMappingModel
from agentflow_core.plugins.contracts import ScopeRef, ScopeWriteRequest
from agentflow_core.plugins.scope_lifecycle import validate_scope_writes_in_session
from agentflow_core.scoping._scoped_storage_common import (
    DatabaseProvider,
    default_database_provider,
    validate_key,
    validate_optional_string,
    validate_required_string,
)
from agentflow_core.utils.db_session import session_scope, write_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class TenantMapping:
    id: str | None
    provider: str
    external_scope_type: str
    external_scope_id: str
    display_name: str | None
    agentflow_tenant: str
    created_at: datetime | None
    updated_at: datetime | None


def _mapping_from_model(row: TenantMappingModel) -> TenantMapping:
    return TenantMapping(
        id=str(row.id) if row.id is not None else None,
        provider=row.provider,
        external_scope_type=row.external_scope_type,
        external_scope_id=row.external_scope_id,
        display_name=row.display_name,
        agentflow_tenant=row.agentflow_tenant,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


class TenantMappingService:
    """Persistence for provider-agnostic tenant mapping rows."""

    def __init__(self, database_provider: DatabaseProvider = default_database_provider) -> None:
        self._database_provider = database_provider

    async def upsert_mapping(
        self,
        *,
        provider: str,
        external_scope_type: str,
        external_scope_id: str,
        agentflow_tenant: str,
        display_name: str | None = None,
        session: AsyncSession | None = None,
    ) -> TenantMapping:
        provider = validate_key(provider, "provider")
        external_scope_type = validate_key(external_scope_type, "external_scope_type")
        external_scope_id = validate_required_string(external_scope_id, "external_scope_id")
        agentflow_tenant = validate_tenant_name(validate_key(agentflow_tenant, "agentflow_tenant", max_length=63))
        display_name = validate_optional_string(display_name, "display_name")

        insert_stmt = pg_insert(TenantMappingModel).values(
            provider=provider,
            external_scope_type=external_scope_type,
            external_scope_id=external_scope_id,
            display_name=display_name,
            agentflow_tenant=agentflow_tenant,
        )
        stmt = insert_stmt.on_conflict_do_update(
            index_elements=["provider", "external_scope_type", "external_scope_id"],
            set_={
                "display_name": insert_stmt.excluded.display_name,
                "agentflow_tenant": insert_stmt.excluded.agentflow_tenant,
                "updated_at": sa.func.now(),
            },
        ).returning(TenantMappingModel)

        db = await self._database_provider()
        async with write_scope(db, session) as session:
            await validate_scope_writes_in_session(
                session,
                (
                    ScopeWriteRequest(
                        scope=ScopeRef(provider=provider, scope_type=external_scope_type, scope_id=external_scope_id)
                    ),
                ),
            )
            result = await session.execute(stmt)
            row = result.scalar_one()
            return _mapping_from_model(row)

    async def list_mappings(
        self,
        *,
        provider: str | None = None,
        external_scope_type: str | None = None,
        agentflow_tenant: str | None = None,
        session: AsyncSession | None = None,
    ) -> list[TenantMapping]:
        conditions = []
        if provider is not None:
            conditions.append(TenantMappingModel.provider == validate_key(provider, "provider"))
        if external_scope_type is not None:
            conditions.append(
                TenantMappingModel.external_scope_type == validate_key(external_scope_type, "external_scope_type")
            )
        if agentflow_tenant is not None:
            conditions.append(
                TenantMappingModel.agentflow_tenant
                == validate_tenant_name(validate_key(agentflow_tenant, "agentflow_tenant", max_length=63))
            )

        stmt = sa.select(TenantMappingModel)
        if conditions:
            stmt = stmt.where(*conditions)
        stmt = stmt.order_by(
            TenantMappingModel.provider,
            TenantMappingModel.external_scope_type,
            TenantMappingModel.external_scope_id,
        )

        db = await self._database_provider()
        async with session_scope(db, session) as read_session:
            result = await read_session.execute(stmt)
            return [_mapping_from_model(row) for row in result.scalars().all()]

    async def delete_mapping(
        self,
        *,
        provider: str,
        external_scope_type: str,
        external_scope_id: str,
        session: AsyncSession | None = None,
    ) -> bool:
        provider = validate_key(provider, "provider")
        external_scope_type = validate_key(external_scope_type, "external_scope_type")
        external_scope_id = validate_required_string(external_scope_id, "external_scope_id")

        stmt = (
            sa.delete(TenantMappingModel)
            .where(
                TenantMappingModel.provider == provider,
                TenantMappingModel.external_scope_type == external_scope_type,
                TenantMappingModel.external_scope_id == external_scope_id,
            )
            .returning(TenantMappingModel.id)
        )

        db = await self._database_provider()
        async with write_scope(db, session) as session:
            result = await session.execute(stmt)
            deleted_id = result.scalar_one_or_none()
            return deleted_id is not None
