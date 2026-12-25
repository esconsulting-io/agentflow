"""Administrative changes and audit evidence commit or roll back together."""

import asyncio
from contextlib import asynccontextmanager
from decimal import Decimal
import importlib
from types import SimpleNamespace
import uuid

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from agentflow_core.budget.active_policy import BudgetCapOverride, get_active_budget_policy_in_session
from agentflow_core.budget.contributions import (
    ScopedBudgetFundingDefinition,
    register_scoped_budget_definition_validator,
    register_scoped_budget_funding_resolver,
    restore_budget_contributions,
    snapshot_budget_contributions,
)
from agentflow_core.budget.policy import BudgetPolicyDocument
from agentflow_core.budget.policy_store import append_budget_policy_version_in_session, ensure_budget_policy_in_session
from agentflow_core.database.connection import tenant_context
from agentflow_core.database.migration_models import BudgetPolicyActive, BudgetPolicyVersion, ScopedConfigOverrideModel
from agentflow_core.plugins.budget_context import BudgetSubject
from agentflow_core.scoping.scoped_config_override_service import ScopedConfigConflictError, ScopedConfigOverrideService
from tests.integration.test_durable_attempt_evidence import isolated_attempts

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def isolated_contributions():
    snapshot = snapshot_budget_contributions()
    try:
        yield
    finally:
        restore_budget_contributions(snapshot)


@asynccontextmanager
async def isolated_definitions(monkeypatch):
    # Policy writes also fence enrolled authorities. Use the real finance schema,
    # even when this audit-only fixture intentionally enrolls no authorities.
    async with isolated_attempts(monkeypatch) as (sessions, engine):
        async with engine.begin() as conn:
            for table in (
                BudgetPolicyVersion.__table__,
                BudgetPolicyActive.__table__,
                ScopedConfigOverrideModel.__table__,
            ):
                await conn.run_sync(lambda sync, table=table: table.create(sync))
            migration = importlib.import_module("agentflow_core.migrations.versions.0214_budget_change_audit")

            def upgrade(connection):
                with Operations.context(MigrationContext.configure(connection)):
                    migration.upgrade()

            await conn.run_sync(upgrade)
        async with tenant_context("es267-disposable"):
            yield sessions


async def test_saved_zero_cap_bootstraps_without_becoming_default_or_unknown(monkeypatch):
    async with isolated_definitions(monkeypatch) as sessions:
        async with sessions() as session:
            await ensure_budget_policy_in_session(
                session, policy_id="default", default_document=BudgetPolicyDocument(monthly_cap_usd="100")
            )
            await append_budget_policy_version_in_session(
                session,
                policy_id="default",
                document=BudgetPolicyDocument(monthly_cap_usd="0"),
                expected_lock_version=1,
                updated_by_user_id="admin",
                request_id="pause",
                cap_override=BudgetCapOverride(monthly_budget_usd=Decimal("0")),
            )
            await ensure_budget_policy_in_session(
                session, policy_id="default", default_document=BudgetPolicyDocument(monthly_cap_usd="100")
            )
            await session.commit()
        async with sessions() as session:
            saved = await get_active_budget_policy_in_session(session, policy_id="default")
        assert saved.document.monthly_cap_usd == 0
        assert saved.cap_override is not None
        assert saved.cap_override.monthly_budget_usd == 0


async def test_policy_edit_records_exact_old_new_and_rollback_cannot_publish_audit(monkeypatch):
    async with isolated_definitions(monkeypatch) as sessions:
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
                cap_override=BudgetCapOverride(monthly_budget_usd=Decimal("200")),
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
                cap_override=BudgetCapOverride(monthly_budget_usd=None),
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
        assert rows[0]["old_value"]["cap_override"] == {"monthly_budget_usd": None}
        assert rows[0]["new_value"]["cap_override"] == {"monthly_budget_usd": "200"}
        assert active.cap_override == BudgetCapOverride(monthly_budget_usd=Decimal("200"))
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
        "agentflow_core.scoping.scoped_config_override_service.revoke_runtime_snapshots_for_scope_in_session", revoke
    )
    provider = "audit-" + uuid.uuid4().hex
    register_scoped_budget_definition_validator(provider, lambda **_kwargs: None)
    register_scoped_budget_funding_resolver(
        provider,
        lambda *, scope, document: ScopedBudgetFundingDefinition(
            (BudgetSubject(provider=provider, subject_type="account", subject_id=scope.scope_id),),
            "default",
            Decimal(document["monthly_budget_usd"]) if "monthly_budget_usd" in document else None,
        ),
    )
    async with isolated_definitions(monkeypatch) as sessions:
        async with sessions() as session:
            await ensure_budget_policy_in_session(
                session, policy_id="default", default_document=BudgetPolicyDocument(monthly_cap_usd="100")
            )
            await session.commit()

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
        # A whole-document editor loaded version 1 before the budget PATCH.
        # It must not revert that newer budget, publish audit, or schedule policy work.
        async with sessions() as session:
            changes_before = await session.scalar(sa.text("SELECT count(*) FROM funder_policy_changes"))
        for expected in (0, created.lock_version):
            with pytest.raises(ScopedConfigConflictError, match="reload before saving"):
                await service.upsert_override(
                    **target,
                    override_document={"budget": {"monthly_budget_usd": "100"}, "tools": {}},
                    expected_lock_version=expected,
                    request_id="stale-put",
                )
        current = await service.get_override(provider=provider, scope_type="account", scope_id="a")
        assert current is not None
        assert current.lock_version == 2
        assert current.override_document == {"budget": {"monthly_budget_usd": "200"}}
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_policy_changes")) == changes_before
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


async def test_concurrent_policy_writers_have_one_winner_and_one_audit(monkeypatch):
    from agentflow_core.budget.policy_store import BudgetPolicyConflictError

    async with isolated_definitions(monkeypatch) as sessions:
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

        results = await asyncio.gather(edit("200"), edit("300"), return_exceptions=True)
        assert results.count("committed") == 1, results
        assert results.count("conflict") == 1, results
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM budget_change_audit")) == 1


async def test_user_cap_edit_and_clear_are_audited_atomically(monkeypatch):
    from agentflow_core.budget.user_settings import set_user_monthly_budget

    async with isolated_definitions(monkeypatch) as sessions:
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

        monkeypatch.setattr("agentflow_core.budget.user_settings.get_database", database)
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
        "agentflow_core.scoping.scoped_config_override_service.revoke_runtime_snapshots_for_scope_in_session", revoke
    )
    async with isolated_definitions(monkeypatch) as sessions:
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
            expected_lock_version=1,
        )
        assert saved.override_document == {"budget": legacy_budget, "theme": {"mode": "new"}}
        patched = await service.patch_override_section(
            provider="legacy-provider",
            scope_type="account",
            scope_id="a",
            section="theme",
            fields={"density": "compact"},
            expected_lock_version=saved.lock_version,
        )
        assert patched.override_document == {"budget": legacy_budget, "theme": {"mode": "new", "density": "compact"}}
        with pytest.raises(ValueError, match="no registered budget definition validator"):
            await service.patch_override_section(
                provider="legacy-provider",
                scope_type="account",
                scope_id="a",
                section="budget",
                fields={"monthly_budget_usd": "200"},
                user_id="admin",
                expected_lock_version=patched.lock_version,
            )
        current = await service.get_override(provider="legacy-provider", scope_type="account", scope_id="a")
        assert current is not None
        assert current.override_document == patched.override_document
        assert current.lock_version == patched.lock_version
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM budget_change_audit")) == 0
