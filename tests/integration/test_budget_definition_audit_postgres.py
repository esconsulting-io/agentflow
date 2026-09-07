"""Administrative changes and audit evidence commit or roll back together."""

import asyncio
from contextlib import asynccontextmanager
import importlib
import os
from types import SimpleNamespace
import uuid

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from framework.budget.policy import BudgetPolicyDocument
from framework.budget.policy_store import (
    append_budget_policy_version_in_session,
    ensure_budget_policy_in_session,
    get_active_budget_policy_in_session,
)
from framework.database.connection import tenant_context
from framework.database.migration_models import BudgetPolicyActive, BudgetPolicyVersion, ScopedConfigOverrideModel
from framework.extensions.budget_context import register_scoped_budget_definition_validator
from framework.services.scoped_config_override_service import ScopedConfigOverrideService

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@asynccontextmanager
async def isolated_definitions():
    url = (os.environ.get("BUDGET_TEST_DATABASE_URL") or os.environ["DATABASE_URL"]).replace(
        "postgresql://", "postgresql+asyncpg://", 1
    )
    if sa.engine.make_url(url).host not in {"localhost", "127.0.0.1", "postgres", "postgresql"}:
        raise RuntimeError("Budget definition tests require an explicitly local disposable PostgreSQL host")
    schema = "es267_" + uuid.uuid4().hex
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    async with engine.begin() as conn:
        await conn.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
        for table in (BudgetPolicyVersion.__table__, BudgetPolicyActive.__table__, ScopedConfigOverrideModel.__table__):
            await conn.run_sync(lambda sync, table=table: table.create(sync))
        migration = importlib.import_module("migrations.versions.0214_budget_change_audit")

        def upgrade(connection):
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()

        await conn.run_sync(upgrade)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with tenant_context("es267-disposable"):
            yield sessions
    finally:
        async with engine.begin() as conn:
            await conn.execute(sa.text(f'DROP SCHEMA "{schema}" CASCADE'))
        await engine.dispose()


async def test_policy_edit_records_exact_old_new_and_rollback_cannot_publish_audit():
    async with isolated_definitions() as sessions:
        async with sessions() as session:
            initial = await ensure_budget_policy_in_session(
                session, policy_id="default", default_document=BudgetPolicyDocument(monthly_cap_usd="100")
            )
            await session.commit()
        async with sessions() as session:
            await append_budget_policy_version_in_session(
                session,
                policy_id="default",
                document=BudgetPolicyDocument(monthly_cap_usd="200"),
                expected_lock_version=1,
                updated_by_user_id="admin",
                request_id="request-1",
                reason="New allowance",
            )
            await session.commit()
        async with sessions() as session:
            await append_budget_policy_version_in_session(
                session,
                policy_id="default",
                document=BudgetPolicyDocument(monthly_cap_usd="300"),
                expected_lock_version=2,
                updated_by_user_id="admin",
                request_id="rolled-back",
                reason="Rollback",
            )
            await session.rollback()
        async with sessions() as session:
            rows = (await session.execute(sa.text("SELECT * FROM budget_change_audit"))).mappings().all()
            active = await get_active_budget_policy_in_session(session, policy_id="default")
        assert len(rows) == 1
        assert rows[0]["tenant_name"] == "es267-disposable"
        assert rows[0]["actor_id"] == "admin"
        assert rows[0]["request_id"] == "request-1"
        assert rows[0]["reason"] == "New allowance"
        assert rows[0]["old_value"]["monthly_cap_usd"] == "100.00000000"
        assert rows[0]["new_value"]["monthly_cap_usd"] == "200.00000000"
        assert rows[0]["effective_from"].tzinfo is not None
        assert initial.document.monthly_cap_usd == 100
        assert active.document.monthly_cap_usd == 200
        async with sessions() as session:
            with pytest.raises(sa.exc.DBAPIError, match="append-only"):
                await session.execute(sa.text("DELETE FROM budget_change_audit"))
            await session.rollback()


async def test_scoped_put_patch_delete_all_audit_budget_changes(monkeypatch):
    # Snapshot revocation is an existing collaborator, not the audit behavior.
    async def revoke(*args, **kwargs):
        return None

    monkeypatch.setattr(
        "framework.services.scoped_config_override_service.revoke_runtime_snapshots_for_scope_in_session", revoke
    )
    provider = "audit-" + uuid.uuid4().hex
    register_scoped_budget_definition_validator(provider, lambda **_kwargs: None)
    async with isolated_definitions() as sessions:

        async def database():
            return SimpleNamespace(async_session_factory=sessions)

        service = ScopedConfigOverrideService(database)
        target = {"provider": provider, "scope_type": "account", "scope_id": "a", "user_id": "admin"}
        created = await service.upsert_override(
            **target, override_document={"budget": {"monthly_budget_usd": "100"}}, request_id="create"
        )
        await service.patch_override_section(
            **target,
            section="budget",
            fields={"monthly_budget_usd": "200"},
            expected_lock_version=created.lock_version,
            request_id="patch",
        )
        assert await service.clear_override(**target, request_id="delete")
        async with sessions() as session:
            rows = (await session.execute(sa.text("SELECT * FROM budget_change_audit ORDER BY id"))).mappings().all()
        assert [row["request_id"] for row in rows] == ["create", "patch", "delete"]
        assert [row["old_value"] for row in rows] == [
            None,
            {"monthly_budget_usd": "100"},
            {"monthly_budget_usd": "200"},
        ]
        assert [row["new_value"] for row in rows] == [
            {"monthly_budget_usd": "100"},
            {"monthly_budget_usd": "200"},
            None,
        ]


async def test_concurrent_policy_writers_have_one_winner_and_one_audit():
    from framework.budget.policy_store import BudgetPolicyConflictError

    async with isolated_definitions() as sessions:
        async with sessions() as session:
            await ensure_budget_policy_in_session(
                session, policy_id="default", default_document=BudgetPolicyDocument(monthly_cap_usd="100")
            )
            await session.commit()

        async def edit(amount):
            async with sessions() as session:
                try:
                    await append_budget_policy_version_in_session(
                        session,
                        policy_id="default",
                        document=BudgetPolicyDocument(monthly_cap_usd=amount),
                        expected_lock_version=1,
                        updated_by_user_id="admin",
                        request_id=str(amount),
                    )
                    await session.commit()
                    return "committed"
                except BudgetPolicyConflictError:
                    await session.rollback()
                    return "conflict"

        assert sorted(await asyncio.gather(edit("200"), edit("300"))) == ["committed", "conflict"]
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM budget_change_audit")) == 1


async def test_user_cap_edit_and_clear_are_audited_atomically(monkeypatch):
    from framework.services.user_budget_service import set_user_monthly_budget

    async with isolated_definitions() as sessions:
        async with sessions() as session:
            await session.execute(
                sa.text("""
                CREATE TABLE user_budget_config (
                    user_id TEXT PRIMARY KEY, monthly_budget_usd NUMERIC(10,2),
                    updated_by_user_id TEXT, updated_at TIMESTAMPTZ
                )
            """)
            )
            await session.commit()

        async def database():
            return SimpleNamespace(async_session_factory=sessions)

        monkeypatch.setattr("framework.services.user_budget_service.get_database", database)
        await set_user_monthly_budget("subject", 25.0, updated_by="admin", request_id="set")
        await set_user_monthly_budget("subject", None, updated_by="admin", request_id="clear")
        async with sessions() as session:
            rows = (await session.execute(sa.text("SELECT * FROM budget_change_audit ORDER BY id"))).mappings().all()
            assert await session.scalar(sa.text("SELECT count(*) FROM user_budget_config")) == 0
        assert [row["request_id"] for row in rows] == ["set", "clear"]
        assert rows[1]["old_value"] == {"monthly_budget_usd": "25.00"}
        assert rows[1]["new_value"] is None


async def test_unrelated_scoped_edit_preserves_unchanged_legacy_budget(monkeypatch):
    async def revoke(*args, **kwargs):
        return None

    monkeypatch.setattr(
        "framework.services.scoped_config_override_service.revoke_runtime_snapshots_for_scope_in_session", revoke
    )
    async with isolated_definitions() as sessions:
        legacy_budget = {"monthlyBudgetUsd": "100", "poolEnabled": True}
        async with sessions() as session:
            session.add(
                ScopedConfigOverrideModel(
                    provider="legacy-provider",
                    scope_type="account",
                    scope_id="a",
                    override_document={"budget": legacy_budget, "theme": {"mode": "old"}},
                    lock_version=1,
                )
            )
            await session.commit()

        async def database():
            return SimpleNamespace(async_session_factory=sessions)

        service = ScopedConfigOverrideService(database)
        saved = await service.upsert_override(
            provider="legacy-provider",
            scope_type="account",
            scope_id="a",
            user_id="admin",
            override_document={"budget": legacy_budget, "theme": {"mode": "new"}},
        )
        assert saved.override_document == {"budget": legacy_budget, "theme": {"mode": "new"}}
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM budget_change_audit")) == 0
