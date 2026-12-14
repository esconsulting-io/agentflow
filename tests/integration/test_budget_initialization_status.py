"""Readiness must observe saved policy and live authority without repairing either."""

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import importlib
from unittest.mock import AsyncMock

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from config import settings as config
from framework.budget.initialization_status import inspect_budget_initialization
from framework.budget.providers import tenant_budget_context
from framework.workers.funder_recovery_worker import reconcile_missing_tenant_budget
from tests.integration.test_funder_enrollment import enrollment_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def inspect(sessions, authority=None, **kwargs):
    return await inspect_budget_initialization(
        sessions,
        context=tenant_budget_context("budget-disposable"),
        environment="test",
        period_start=datetime.now(timezone.utc).date().replace(day=1),
        live_reader=authority.read if authority else None,
        **kwargs,
    )


async def test_diagnostics_never_initialize_missing_policy_or_authority(monkeypatch):
    async with enrollment_stack(monkeypatch) as (sessions, _, _, _, authority):
        async with sessions() as session:
            await session.execute(sa.text("DELETE FROM budget_policy_active"))
            await session.commit()
        status = await inspect(sessions, authority)
        assert (status.policy_state, status.authority_state, status.ready) == ("inconsistent", "absent", False)
        async with sessions() as session:
            await session.execute(sa.text("DELETE FROM budget_policy_versions"))
            await session.commit()
        status = await inspect(sessions, authority)
        assert (status.policy_state, status.authority_state, status.reason) == ("missing", "absent", "policy_missing")
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM budget_policy_active")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_authorities")) == 0


@pytest.mark.parametrize(
    "mutation", [None, "redis", "digest", "shard", "template", "cap", "scope", "rebuilding", "retired"]
)
async def test_ready_requires_compatible_durable_and_live_authority(monkeypatch, mutation):
    monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
    async with enrollment_stack(monkeypatch) as (sessions, _, _, _, authority):
        assert await reconcile_missing_tenant_budget(sessions, authority) == "initialized"
        from framework.budget.funder_delivery import fence_from_row

        async with sessions() as session:
            row = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
            fence = fence_from_row(row)
            changes = {
                "shard": "environment='other'",
                "template": "policy_template_id='other'",
                "cap": "cap_usd=99",
                "digest": "policy_digest=repeat('0',64)",
                "scope": "cap_scope_provider='other',cap_scope_type='account',cap_scope_id='other'",
                "rebuilding": "status='rebuilding'",
                "retired": "status='retired'",
            }
            if mutation in changes:
                await session.execute(sa.text("UPDATE funder_authorities SET " + changes[mutation]))
                await session.commit()
            before = await session.scalar(sa.text("SELECT to_jsonb(a) FROM funder_authorities a"))
        if mutation == "redis":
            await authority.redis.delete(fence.state_key)
        try:
            assert not (await inspect(sessions)).ready
            status = await inspect(sessions, authority)
            assert status.ready is (mutation is None)
            assert status.live_verification == (
                "verified" if mutation is None else "unavailable" if mutation in {"redis", "digest"} else "not_checked"
            )
            async with sessions() as session:
                assert await session.scalar(sa.text("SELECT to_jsonb(a) FROM funder_authorities a")) == before
            if mutation == "redis":
                assert not await authority.redis.exists(fence.state_key)
        finally:
            keys = [key async for key in authority.redis.scan_iter(match=f"{fence.prefix}:*")]
            if keys:
                await authority.redis.delete(*keys)


async def test_completed_template_cap_edit_uses_transition_fence_not_document_digest(monkeypatch):
    from framework.budget.active_policy import get_active_budget_policy_in_session
    from framework.budget.funder_policy_changes import deliver_due_policy_changes
    from framework.budget.policy_store import append_budget_policy_version_in_session

    monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
    async with enrollment_stack(monkeypatch) as (sessions, database, _, _, authority):
        assert await reconcile_missing_tenant_budget(sessions, authority) == "initialized"
        try:
            assert (await inspect(sessions, authority)).ready
            async with database.begin() as conn:

                def create_audit(sync):
                    with Operations.context(MigrationContext.configure(sync)):
                        importlib.import_module("migrations.versions.0214_budget_change_audit").upgrade()

                await conn.run_sync(create_audit)
            async with sessions() as session:
                current = await get_active_budget_policy_in_session(session, policy_id="default")
                updated = await append_budget_policy_version_in_session(
                    session,
                    policy_id="default",
                    document=current.document.model_copy(update={"monthly_cap_usd": Decimal("75")}),
                    expected_lock_version=current.lock_version,
                    updated_by_user_id="qa",
                )
                await session.commit()
            pending = await inspect(sessions, authority)
            assert (pending.ready, pending.authority_state) == (False, "rebuilding")
            assert await deliver_due_policy_changes(sessions, authority) == {"applied": 1}
            async with sessions() as session:
                row = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
                assert row["policy_digest"] != updated.digest
                assert row["cap_usd"] == Decimal("75")
            assert (await inspect(sessions, authority)).ready
        finally:
            from framework.budget.funder_delivery import fence_from_row

            async with sessions() as session:
                row = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
            fence = fence_from_row(row)
            keys = [key async for key in authority.redis.scan_iter(match=f"{fence.prefix}:*")]
            if keys:
                await authority.redis.delete(*keys)


@pytest.mark.parametrize("scoped_enrollment", [False, True])
async def test_tenant_funder_accepts_product_context_for_unscoped_or_scoped_enrollment(monkeypatch, scoped_enrollment):
    from framework.budget.contributions import (
        ScopedBudgetFundingDefinition,
        register_scoped_budget_funding_resolver,
        restore_budget_contributions,
        snapshot_budget_contributions,
    )
    from framework.budget.funder_enrollment import enroll_funder
    from framework.budget.identity import canonical_budget_subject_key
    from framework.database.migration_models import ScopedConfigOverrideModel
    from framework.plugins.budget_context import BudgetContext, BudgetSubject
    from framework.plugins.contracts import ScopeRef

    owner = ScopeRef(provider="fabrikam", scope_type="product", scope_id="qa-product")
    subject = BudgetSubject(provider="fabrikam", subject_type="tenant", subject_id="budget-disposable")
    context = BudgetContext(
        provider="fabrikam",
        funder_subject=subject,
        override_path=(owner,),
        allowance_override_scope=owner if scoped_enrollment else None,
        allowance_override_usd=Decimal("100") if scoped_enrollment else None,
        allowance_source_version="1" if scoped_enrollment else None,
    )
    snapshot = snapshot_budget_contributions()
    try:
        async with enrollment_stack(monkeypatch) as (sessions, database, _, fence, authority):
            async with database.begin() as conn:
                await conn.run_sync(lambda sync: ScopedConfigOverrideModel.__table__.create(sync, checkfirst=True))

            def resolve(*, scope, document):
                assert scope == owner
                assert document == {"cap": "100"}
                return ScopedBudgetFundingDefinition((subject,), "default", Decimal("100"))

            register_scoped_budget_funding_resolver("fabrikam", resolve)
            if scoped_enrollment:
                async with sessions() as session:
                    session.add(
                        ScopedConfigOverrideModel(
                            provider="fabrikam",
                            scope_type="product",
                            scope_id=owner.scope_id,
                            override_document={"budget": {"cap": "100"}},
                        )
                    )
                    await session.commit()
            target = await enroll_funder(
                sessions,
                authority,
                replace(fence, subject_key=canonical_budget_subject_key(context)),
                actor="qa",
                reason="tenant funding reached through product scope",
                include_unscoped=True,
                context=context,
            )
            try:
                status = await inspect_budget_initialization(
                    sessions,
                    context=context,
                    environment="test",
                    period_start=target.period_start,
                    live_reader=authority.read,
                )
                assert (status.ready, status.reason) == (True, "ready")
                if scoped_enrollment:
                    wrong = context.model_copy(
                        update={
                            "override_path": (ScopeRef(provider="fabrikam", scope_type="product", scope_id="other"),),
                            "allowance_override_scope": ScopeRef(
                                provider="fabrikam", scope_type="product", scope_id="other"
                            ),
                        }
                    )
                    status = await inspect_budget_initialization(
                        sessions,
                        context=wrong,
                        environment="test",
                        period_start=target.period_start,
                        live_reader=authority.read,
                    )
                    assert (status.ready, status.reason) == (False, "context_mismatch")
            finally:
                keys = [key async for key in authority.redis.scan_iter(match=f"{target.prefix}:*")]
                if keys:
                    await authority.redis.delete(*keys)
    finally:
        restore_budget_contributions(snapshot)


async def test_unavailable_database_is_not_absent_state():
    from framework.database.connection import tenant_context

    @asynccontextmanager
    async def unavailable():
        raise ConnectionError("database unavailable")
        yield  # pragma: no cover

    async with tenant_context("budget-disposable"):
        status = await inspect(unavailable)
    assert status.policy_state is None
    assert (status.authority_state, status.reason, status.ready) == ("unavailable", "database_unavailable", False)


@pytest.mark.parametrize("corruption", ["digest", "document", "unsupported"])
async def test_saved_policy_must_be_valid_and_supported(monkeypatch, corruption):
    from framework.budget.policy import BudgetPolicyDocument
    from framework.budget.policy_store import budget_policy_digest

    async with enrollment_stack(monkeypatch) as (sessions, _, _, _, _):
        async with sessions() as session:
            if corruption == "unsupported":
                document = BudgetPolicyDocument(
                    monthly_cap_usd="100",
                    counter_rules={
                        "team": {"counter_kind": "team", "selector": {"team_id": "qa"}, "monthly_cap_usd": "10"}
                    },
                )
                await session.execute(
                    sa.text(
                        "UPDATE budget_policy_versions SET policy_document=CAST(:doc AS jsonb), policy_digest=:digest"
                    ),
                    {"doc": document.model_dump_json(), "digest": budget_policy_digest(document)},
                )
            else:
                change = "policy_digest=repeat('0',64)" if corruption == "digest" else "policy_document='{}'::jsonb"
                await session.execute(sa.text("UPDATE budget_policy_versions SET " + change))
            await session.commit()
        status = await inspect(sessions)
        assert status.reason == ("policy_unsupported" if corruption == "unsupported" else "policy_inconsistent")
        assert not status.ready


async def test_inspection_is_read_only_and_bounded_with_many_unrelated_policies(monkeypatch):
    async with enrollment_stack(monkeypatch) as (sessions, database, _, _, _):

        @asynccontextmanager
        async def read_only():
            async with sessions() as session:
                await session.execute(sa.text("SET TRANSACTION READ ONLY"))
                yield session

        statements = []

        def record(_conn, _cursor, statement, _parameters, _context, _executemany):
            statements.append(statement)

        for count in (1, 100):
            async with sessions() as session:
                await session.execute(
                    sa.text("""
                    INSERT INTO budget_policy_versions(policy_id,version,policy_document,policy_digest)
                    SELECT 'unrelated-' || n,1,'{}'::jsonb,repeat('0',64) FROM generate_series(1,:count) n
                    ON CONFLICT DO NOTHING
                """),
                    {"count": count},
                )
                await session.commit()
            statements.clear()
            sa.event.listen(database.sync_engine, "before_cursor_execute", record)
            try:
                status = await inspect(read_only)
                assert status.reason == "authority_absent"
                assert len(statements) == 4  # Includes fixture's read-only transaction declaration.
            finally:
                sa.event.remove(database.sync_engine, "before_cursor_execute", record)


async def test_wrong_tenant_context_is_rejected_before_io(monkeypatch):
    from framework.database.connection import tenant_context

    sessions = AsyncMock()
    async with tenant_context("other-tenant"):
        with pytest.raises(ValueError, match="active tenant"):
            await inspect(sessions)
    sessions.assert_not_called()


async def test_permission_failure_is_not_missing_policy(monkeypatch):
    from sqlalchemy.exc import DBAPIError

    from framework.database.connection import tenant_context

    class Denied(Exception):
        sqlstate = "42501"

    @asynccontextmanager
    async def denied():
        raise DBAPIError("SELECT", {}, Denied())
        yield  # pragma: no cover

    async with tenant_context("budget-disposable"):
        status = await inspect(denied)
    assert (status.policy_state, status.reason, status.ready) == (None, "permission_denied", False)
