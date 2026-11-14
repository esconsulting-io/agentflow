"""Generic provider-scoped configuration override storage."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
from typing import Any
import uuid

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError

from framework.budget.audit import audit_budget_change
from framework.budget.contributed_context import validate_scoped_budget_definition
from framework.database.migration_models import ScopedConfigOverrideModel
from framework.execution.runtime_sessions import revoke_runtime_snapshots_for_scope_in_session
from framework.plugins.contracts import ScopeRef, ScopeWriteRequest
from framework.services._scoped_storage_common import (
    DatabaseProvider,
    default_database_provider,
    normalize_json_object,
    normalize_key,
    normalize_optional_string,
    normalize_required_string,
    normalize_scope_path,
)
from framework.services.scope_lifecycle import validate_scope_writes_in_session


class ScopedConfigConflictError(RuntimeError):
    """The scoped document changed after an editor loaded it."""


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
    lock_version: int = 1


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
        lock_version=int(row.lock_version),
    )


class ScopedConfigOverrideService:
    """Persistence for provider-agnostic scoped configuration documents."""

    def __init__(self, database_provider: DatabaseProvider = default_database_provider) -> None:
        self._database_provider = database_provider

    @staticmethod
    async def _lock(session: Any, provider: str, scope_type: str, scope_id: str) -> None:
        # The transaction lock also serializes absent-row creates with PATCH/DELETE.
        await session.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": json.dumps(["scoped_config", provider, scope_type, scope_id])},
        )

    @staticmethod
    async def _audit(
        session: Any,
        *,
        provider: str,
        scope_type: str,
        scope_id: str,
        user_id: str | None,
        old: dict[str, Any],
        new: dict[str, Any],
        request_id: str | None,
        reason: str,
    ) -> tuple[uuid.UUID, ...]:
        if old.get("budget") == new.get("budget"):
            return ()
        if user_id is None:
            raise ValueError("Budget changes require an identified actor")
        await audit_budget_change(
            session,
            resource_type="scoped_budget",
            resource_id=json.dumps([provider, scope_type, scope_id]),
            actor_id=user_id,
            request_id=request_id,
            reason=reason,
            old_value=old.get("budget"),
            new_value=new.get("budget"),
        )
        from framework.budget.funder_policy_changes import prepare_scoped_cap_changes_in_session

        return await prepare_scoped_cap_changes_in_session(
            session,
            scope=ScopeRef(provider=provider, scope_type=scope_type, scope_id=scope_id),
            document=new.get("budget") or {},
            actor=user_id,
            reason=reason,
        )

    @staticmethod
    async def _deliver_budget_changes(db: Any, changes: tuple[uuid.UUID, ...]) -> None:
        if not changes:
            return
        from framework.budget.funder_authority import AuthorityUnavailable
        from framework.budget.funder_policy_changes import deliver_funder_policy_change
        from framework.budget.funder_runtime import runtime_authority

        try:
            authority = runtime_authority()
            for change_id in changes:
                await deliver_funder_policy_change(db.async_session_factory, authority, change_id=change_id)
        except AuthorityUnavailable as exc:
            raise AuthorityUnavailable(
                "Scoped budget saved; admission synchronization is pending automatic retry"
            ) from exc

    async def upsert_override(
        self,
        *,
        provider: str,
        scope_type: str,
        scope_id: str,
        override_document: dict[str, Any],
        display_name: str | None = None,
        user_id: str | None = None,
        request_id: str | None = None,
        reason: str = "Administrative scoped budget update",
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
                "lock_version": ScopedConfigOverrideModel.lock_version + 1,
            },
        ).returning(ScopedConfigOverrideModel)

        db = await self._database_provider()
        async with db.async_session_factory() as session:
            await validate_scope_writes_in_session(
                session,
                (ScopeWriteRequest(scope=ScopeRef(provider=provider, scope_type=scope_type, scope_id=scope_id)),),
            )
            await self._lock(session, provider, scope_type, scope_id)
            old = await session.scalar(
                sa.select(ScopedConfigOverrideModel.override_document).where(
                    ScopedConfigOverrideModel.provider == provider,
                    ScopedConfigOverrideModel.scope_type == scope_type,
                    ScopedConfigOverrideModel.scope_id == scope_id,
                )
            )
            old_document = old if old is not None else {}
            if "budget" in override_document and old_document.get("budget") != override_document["budget"]:
                validate_scoped_budget_definition(
                    provider=provider, scope_type=scope_type, document=override_document["budget"]
                )
            result = await session.execute(stmt)
            row = result.scalar_one()
            changes = await self._audit(
                session,
                provider=provider,
                scope_type=scope_type,
                scope_id=scope_id,
                user_id=user_id,
                old=old_document,
                new=override_document,
                request_id=request_id,
                reason=reason,
            )
            await revoke_runtime_snapshots_for_scope_in_session(
                session,
                provider=provider,
                scope_type=scope_type,
                scope_id=scope_id,
            )
            await session.commit()
            result_override = _override_from_model(row)
        await self._deliver_budget_changes(db, changes)
        return result_override

    async def patch_override_section(
        self,
        *,
        provider: str,
        scope_type: str,
        scope_id: str,
        section: str,
        fields: dict[str, Any],
        expected_lock_version: int,
        display_name: str | None = None,
        user_id: str | None = None,
        request_id: str | None = None,
        reason: str = "Administrative scoped budget update",
    ) -> ScopedConfigOverride:
        """CAS-patch one section while preserving unrelated scoped settings."""

        provider = normalize_key(provider, "provider")
        scope_type = normalize_key(scope_type, "scope_type")
        scope_id = normalize_required_string(scope_id, "scope_id")
        section = normalize_key(section, "section")
        display_name = normalize_optional_string(display_name, "display_name")
        user_id = normalize_optional_string(user_id, "user_id")
        fields = normalize_json_object(fields, "fields")
        if expected_lock_version < 0:
            raise ValueError("expected_lock_version must be non-negative")

        db = await self._database_provider()
        async with db.async_session_factory() as session:
            await validate_scope_writes_in_session(
                session,
                (ScopeWriteRequest(scope=ScopeRef(provider=provider, scope_type=scope_type, scope_id=scope_id)),),
            )
            await self._lock(session, provider, scope_type, scope_id)
            row = (
                (
                    await session.execute(
                        sa.select(ScopedConfigOverrideModel)
                        .where(
                            ScopedConfigOverrideModel.provider == provider,
                            ScopedConfigOverrideModel.scope_type == scope_type,
                            ScopedConfigOverrideModel.scope_id == scope_id,
                        )
                        .with_for_update()
                    )
                )
                .scalars()
                .one_or_none()
            )
            creating = row is None
            if creating:
                if expected_lock_version != 0:
                    raise ScopedConfigConflictError("Scoped configuration changed; reload before saving")
                document: dict[str, Any] = {}
                row = ScopedConfigOverrideModel(
                    provider=provider,
                    scope_type=scope_type,
                    scope_id=scope_id,
                    display_name=display_name,
                    override_document=document,
                    created_by_user_id=user_id,
                    updated_by_user_id=user_id,
                    lock_version=1,
                )
                session.add(row)
            else:
                if int(row.lock_version) != expected_lock_version:
                    raise ScopedConfigConflictError("Scoped configuration changed; reload before saving")
                document = dict(row.override_document or {})
                row.lock_version = int(row.lock_version) + 1
                row.updated_by_user_id = user_id
                if display_name is not None:
                    row.display_name = display_name

            old_document = dict(document)
            current_section = document.get(section)
            if current_section is not None and not isinstance(current_section, dict):
                raise ValueError(f"{section} scoped configuration must be an object")
            patched = dict(current_section or {})
            for key, value in fields.items():
                normalized_key = normalize_key(key, "field name")
                if value is None:
                    patched.pop(normalized_key, None)
                else:
                    patched[normalized_key] = value
            if patched:
                document[section] = patched
            else:
                document.pop(section, None)
            if section == "budget" and patched and old_document.get("budget") != patched:
                validate_scoped_budget_definition(provider=provider, scope_type=scope_type, document=patched)
            row.override_document = document
            try:
                await session.flush()
            except IntegrityError as exc:
                await session.rollback()
                if creating:
                    raise ScopedConfigConflictError("Scoped configuration changed; reload before saving") from exc
                raise
            changes = await self._audit(
                session,
                provider=provider,
                scope_type=scope_type,
                scope_id=scope_id,
                user_id=user_id,
                old=old_document,
                new=document,
                request_id=request_id,
                reason=reason,
            )
            await revoke_runtime_snapshots_for_scope_in_session(
                session,
                provider=provider,
                scope_type=scope_type,
                scope_id=scope_id,
            )
            await session.commit()
            result_override = _override_from_model(row)
        await self._deliver_budget_changes(db, changes)
        return result_override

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
        user_id: str | None = None,
        request_id: str | None = None,
        reason: str = "Administrative scoped budget removal",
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
            .returning(ScopedConfigOverrideModel.override_document)
        )

        db = await self._database_provider()
        async with db.async_session_factory() as session:
            await self._lock(session, provider, scope_type, scope_id)
            result = await session.execute(stmt)
            deleted_id = result.scalar_one_or_none()
            changes = ()
            if deleted_id is not None:
                changes = await self._audit(
                    session,
                    provider=provider,
                    scope_type=scope_type,
                    scope_id=scope_id,
                    user_id=user_id,
                    old=deleted_id,
                    new={},
                    request_id=request_id,
                    reason=reason,
                )
                await revoke_runtime_snapshots_for_scope_in_session(
                    session,
                    provider=provider,
                    scope_type=scope_type,
                    scope_id=scope_id,
                )
            await session.commit()
        await self._deliver_budget_changes(db, changes)
        return deleted_id is not None
