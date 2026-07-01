"""Generic provider-scoped configuration override storage."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert

from framework.database.migration_models import ScopedConfigOverrideModel
from framework.plugins.contracts import ScopeRef
from framework.services._scoped_storage_common import (
    DatabaseProvider,
    default_database_provider,
    normalize_json_object,
    normalize_key,
    normalize_optional_string,
    normalize_required_string,
    normalize_scope_path,
)


@dataclass(frozen=True, slots=True)
class ScopedConfigOverride:
    id: str | None
    provider: str
    scope_type: str
    scope_id: str
    display_name: str | None
    override_document: dict[str, Any]
    created_by_user_id: str | None
    updated_by_user_id: str | None
    created_at: datetime | None
    updated_at: datetime | None


def _override_from_model(row: ScopedConfigOverrideModel) -> ScopedConfigOverride:
    return ScopedConfigOverride(
        id=str(row.id) if row.id is not None else None,
        provider=row.provider,
        scope_type=row.scope_type,
        scope_id=row.scope_id,
        display_name=row.display_name,
        override_document=dict(row.override_document or {}),
        created_by_user_id=row.created_by_user_id,
        updated_by_user_id=row.updated_by_user_id,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


class ScopedConfigOverrideService:
    """Persistence for provider-agnostic scoped configuration documents."""

    def __init__(self, database_provider: DatabaseProvider = default_database_provider) -> None:
        self._database_provider = database_provider

    async def upsert_override(
        self,
        *,
        provider: str,
        scope_type: str,
        scope_id: str,
        override_document: dict[str, Any],
        display_name: str | None = None,
        user_id: str | None = None,
    ) -> ScopedConfigOverride:
        provider = normalize_key(provider, "provider")
        scope_type = normalize_key(scope_type, "scope_type")
        scope_id = normalize_required_string(scope_id, "scope_id")
        display_name = normalize_optional_string(display_name, "display_name")
        user_id = normalize_optional_string(user_id, "user_id")
        override_document = normalize_json_object(override_document, "override_document")

        insert_stmt = pg_insert(ScopedConfigOverrideModel).values(
            provider=provider,
            scope_type=scope_type,
            scope_id=scope_id,
            display_name=display_name,
            override_document=override_document,
            created_by_user_id=user_id,
            updated_by_user_id=user_id,
        )
        stmt = insert_stmt.on_conflict_do_update(
            index_elements=["provider", "scope_type", "scope_id"],
            set_={
                "display_name": insert_stmt.excluded.display_name,
                "override_document": insert_stmt.excluded.override_document,
                "updated_by_user_id": insert_stmt.excluded.updated_by_user_id,
                "updated_at": sa.func.now(),
            },
        ).returning(ScopedConfigOverrideModel)

        db = await self._database_provider()
        async with db.async_session_factory() as session:
            result = await session.execute(stmt)
            row = result.scalar_one()
            await session.commit()
            return _override_from_model(row)

    async def get_override(
        self,
        *,
        provider: str,
        scope_type: str,
        scope_id: str,
    ) -> ScopedConfigOverride | None:
        provider = normalize_key(provider, "provider")
        scope_type = normalize_key(scope_type, "scope_type")
        scope_id = normalize_required_string(scope_id, "scope_id")

        db = await self._database_provider()
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.select(ScopedConfigOverrideModel).where(
                    ScopedConfigOverrideModel.provider == provider,
                    ScopedConfigOverrideModel.scope_type == scope_type,
                    ScopedConfigOverrideModel.scope_id == scope_id,
                )
            )
            row = result.scalar_one_or_none()
            return _override_from_model(row) if row is not None else None

    async def list_overrides(
        self,
        *,
        provider: str | None = None,
        scope_type: str | None = None,
        scope_id: str | None = None,
    ) -> list[ScopedConfigOverride]:
        conditions = []
        if provider is not None:
            conditions.append(ScopedConfigOverrideModel.provider == normalize_key(provider, "provider"))
        if scope_type is not None:
            conditions.append(ScopedConfigOverrideModel.scope_type == normalize_key(scope_type, "scope_type"))
        if scope_id is not None:
            conditions.append(ScopedConfigOverrideModel.scope_id == normalize_required_string(scope_id, "scope_id"))

        stmt = sa.select(ScopedConfigOverrideModel)
        if conditions:
            stmt = stmt.where(*conditions)
        stmt = stmt.order_by(
            ScopedConfigOverrideModel.provider,
            ScopedConfigOverrideModel.scope_type,
            ScopedConfigOverrideModel.scope_id,
        )

        db = await self._database_provider()
        async with db.async_session_factory() as session:
            result = await session.execute(stmt)
            return [_override_from_model(row) for row in result.scalars().all()]

    async def list_overrides_for_path(
        self,
        *,
        provider: str,
        path: list[ScopeRef] | tuple[ScopeRef, ...],
    ) -> list[ScopedConfigOverride]:
        provider = normalize_key(provider, "provider")
        normalized_path = normalize_scope_path(provider=provider, path=path)
        if not normalized_path:
            return []

        scope_keys = [(scope.scope_type, scope.scope_id) for scope in normalized_path]
        stmt = sa.select(ScopedConfigOverrideModel).where(
            ScopedConfigOverrideModel.provider == provider,
            sa.tuple_(ScopedConfigOverrideModel.scope_type, ScopedConfigOverrideModel.scope_id).in_(scope_keys),
        )

        db = await self._database_provider()
        async with db.async_session_factory() as session:
            result = await session.execute(stmt)
            rows_by_scope = {
                (row.scope_type, row.scope_id): _override_from_model(row) for row in result.scalars().all()
            }

        return [rows_by_scope[key] for key in scope_keys if key in rows_by_scope]

    async def clear_override(
        self,
        *,
        provider: str,
        scope_type: str,
        scope_id: str,
    ) -> bool:
        provider = normalize_key(provider, "provider")
        scope_type = normalize_key(scope_type, "scope_type")
        scope_id = normalize_required_string(scope_id, "scope_id")

        stmt = (
            sa.delete(ScopedConfigOverrideModel)
            .where(
                ScopedConfigOverrideModel.provider == provider,
                ScopedConfigOverrideModel.scope_type == scope_type,
                ScopedConfigOverrideModel.scope_id == scope_id,
            )
            .returning(ScopedConfigOverrideModel.id)
        )

        db = await self._database_provider()
        async with db.async_session_factory() as session:
            result = await session.execute(stmt)
            deleted_id = result.scalar_one_or_none()
            await session.commit()
            return deleted_id is not None
