"""Missing scoped authorities converge through the normal financial worker."""

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock
import uuid

import pytest
import sqlalchemy as sa

from agentflow_core.budget import funder_enrollment_requests as requests
from agentflow_core.budget.contributions import (
    register_budget_policy_template_default,
    register_budget_primary_context_provider,
)
from agentflow_core.budget.funder_authority import AuthorityUnavailable
from agentflow_core.budget.funder_first_use import ensure_runtime_fence
from agentflow_core.budget.funder_runtime import load_runtime_fence
from agentflow_core.budget.identity import canonical_budget_subject_key
from agentflow_core.budget.policy import BudgetPolicyDocument
from agentflow_core.config import settings as config
from agentflow_core.database.migration_models import ScopedConfigOverrideModel
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.workers import funder_recovery_worker as worker
from tests.integration.test_budget_repair_cli import operator_stack, scoped_context, setup_scope
from tests.integration.test_durable_attempt_evidence import upgrade_opening_ledger
from tests.integration.test_funder_enrollment import historical_event

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("kind", ["hq_pool", "account"])
async def test_historical_scope_converges_without_operator_repair(monkeypatch, kind):
    async with operator_stack(monkeypatch, opening_ledger=False) as (sessions, database, _, original, authority, _):
        context = scoped_context()
        context = context.model_copy(
            update={"funder_subject": context.funder_subject.model_copy(update={"subject_type": kind})}
        )
        await setup_scope(sessions, database, context)
        fence = replace(original, subject_key=canonical_budget_subject_key(context))
        await historical_event(sessions, fence, "0.10")
        async with database.begin() as conn:
            await conn.run_sync(upgrade_opening_ledger)
        instant = datetime.now(timezone.utc)
        with pytest.raises(AuthorityUnavailable, match="Existing accounting requires recovery"):
            await ensure_runtime_fence(sessions, authority, context=context, instant=instant)
        monkeypatch.setattr(worker, "reconcile_user_counters", AsyncMock(return_value=True))
        token = worker._authority.set(authority)
        try:
            await worker.handle_funder_hourly_reconciliation("budget-disposable", {})
        finally:
            worker._authority.reset(token)
        current = await load_runtime_fence(sessions, context=context, instant=instant)
        state = await authority.read(current)
        assert state.settled_usd == Decimal("0.10")
        assert current.cap_usd == Decimal("25")
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_enrollment_requests")) == 0


async def test_repeated_pooled_access_deduplicates_and_preserves_current_cap(monkeypatch):
    async with operator_stack(monkeypatch, opening_ledger=False) as (sessions, database, _, original, authority, _):
        context = scoped_context()
        await setup_scope(sessions, database, context)
        subject = canonical_budget_subject_key(context)
        await historical_event(sessions, replace(original, subject_key=subject), "4.25")
        async with database.begin() as conn:
            await conn.run_sync(upgrade_opening_ledger)
        await asyncio.gather(
            *(
                requests.request_funder_enrollment(sessions, context=context, period_start=original.period_start)
                for _ in range(20)
            )
        )
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_enrollment_requests")) == 1
            saved = await session.scalar(sa.text("SELECT context FROM funder_enrollment_requests"))
            assert saved["allowanceOverrideUsd"] is None
            assert saved["actorSubject"] is None
            await session.execute(
                sa.update(ScopedConfigOverrideModel).values(
                    override_document={"budget": {"cap": "37", "revision": "new"}}
                )
            )
            await session.commit()
        outcomes = await asyncio.gather(
            requests.reconcile_requested_funders(sessions, authority),
            requests.reconcile_requested_funders(sessions, authority),
        )
        assert sum(item.get("initialized", 0) for item in outcomes) == 1
        refreshed = context.model_copy(update={"allowance_override_usd": Decimal("37")})
        current = await load_runtime_fence(sessions, context=refreshed, instant=datetime.now(timezone.utc))
        assert current.cap_usd == 37
        assert (await authority.read(current)).settled_usd == Decimal("4.25")
        assert await requests.reconcile_requested_funders(sessions, authority) == {}


async def test_blocked_history_retains_request_without_resetting_spend(monkeypatch):
    async with operator_stack(monkeypatch, opening_ledger=False) as (sessions, database, _, original, authority, _):
        context = scoped_context()
        await setup_scope(sessions, database, context)
        subject = canonical_budget_subject_key(context)
        await historical_event(sessions, replace(original, subject_key=subject), "0.10")
        async with database.begin() as conn:
            await conn.run_sync(upgrade_opening_ledger)
        async with sessions() as session:
            await session.execute(
                sa.text("""WITH outbox AS (
                    INSERT INTO persistence_outbox (handler,payload) VALUES ('record_llm_usage','{}') RETURNING id
                )
                INSERT INTO persistence_outbox_llm_usage (outbox_id,usage_budget_subject_key,usage_budget_period_start)
                SELECT id,:subject,:period FROM outbox"""),
                {"subject": subject, "period": original.period_start},
            )
            await session.commit()
        with pytest.raises(AuthorityUnavailable):
            await ensure_runtime_fence(sessions, authority, context=context, instant=datetime.now(timezone.utc))
        assert await requests.reconcile_requested_funders(sessions, authority) == {"blocked": 1}
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_authorities")) == 0
            assert await session.scalar(sa.text("SELECT sum(total_cost_usd) FROM llm_usage_events")) == Decimal("0.10")
            assert await session.scalar(sa.text("SELECT last_error FROM funder_enrollment_requests"))
            assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 1
        assert await requests.reconcile_requested_funders(sessions, authority) == {}


async def test_stale_funding_identity_refuses_enrollment(monkeypatch):
    async with operator_stack(monkeypatch) as (sessions, database, _, original, authority, _):
        context = scoped_context()
        await setup_scope(sessions, database, context)
        await requests.request_funder_enrollment(sessions, context=context, period_start=original.period_start)
        changed = context.model_copy(
            update={"funder_subject": context.funder_subject.model_copy(update={"subject_id": uuid.uuid4().hex})}
        )
        monkeypatch.setattr(requests, "resolve_budget_primary_context", AsyncMock(return_value=changed))
        assert await requests.reconcile_requested_funders(sessions, authority) == {"blocked": 1}
        async with sessions() as session:
            assert "funding path changed" in await session.scalar(
                sa.text("SELECT last_error FROM funder_enrollment_requests")
            )
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_authorities")) == 0


async def test_cancelled_worker_claim_is_resumed_after_lease_expiry(monkeypatch):
    async with operator_stack(monkeypatch) as (sessions, database, _, original, authority, _):
        context = scoped_context()
        await setup_scope(sessions, database, context)
        await requests.request_funder_enrollment(sessions, context=context, period_start=original.period_start)
        resolve = requests.resolve_budget_primary_context
        monkeypatch.setattr(requests, "resolve_budget_primary_context", AsyncMock(side_effect=asyncio.CancelledError))
        with pytest.raises(asyncio.CancelledError):
            await requests.reconcile_requested_funders(sessions, authority)
        monkeypatch.setattr(requests, "resolve_budget_primary_context", resolve)
        assert await requests.reconcile_requested_funders(sessions, authority) == {}
        async with sessions() as session:
            await session.execute(
                sa.text("UPDATE funder_enrollment_requests SET lease_until=now()-interval '1 second'")
            )
            await session.commit()
        assert await requests.reconcile_requested_funders(sessions, authority) == {"initialized": 1}


async def test_captured_month_survives_delayed_enrollment(monkeypatch):
    from datetime import timedelta

    async with operator_stack(monkeypatch, opening_ledger=False) as (sessions, database, _, original, authority, _):
        context = scoped_context()
        await setup_scope(sessions, database, context)
        prior = (original.period_start - timedelta(days=1)).replace(day=1)
        await historical_event(
            sessions, replace(original, subject_key=canonical_budget_subject_key(context), period_start=prior), "2"
        )
        async with database.begin() as conn:
            await conn.run_sync(upgrade_opening_ledger)
        await requests.request_funder_enrollment(sessions, context=context, period_start=prior)
        assert await requests.reconcile_requested_funders(sessions, authority) == {"initialized": 1}
        instant = datetime.combine(prior, datetime.min.time(), tzinfo=timezone.utc)
        current = await load_runtime_fence(sessions, context=context, instant=instant)
        assert (await authority.read(current)).settled_usd == Decimal("2")


async def test_requests_reject_environment_conflict_and_worker_preserves_tenant_binding(monkeypatch):
    async with operator_stack(monkeypatch) as (sessions, database, _, original, authority, _):
        context = scoped_context()
        await setup_scope(sessions, database, context)
        await requests.request_funder_enrollment(sessions, context=context, period_start=original.period_start)
        monkeypatch.setattr(config.settings, "ENVIRONMENT", "other")
        with pytest.raises(AuthorityUnavailable, match="different environment"):
            await requests.request_funder_enrollment(sessions, context=context, period_start=original.period_start)
        assert await requests.reconcile_requested_funders(sessions, authority) == {}
        monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
        async with sessions() as session:
            await session.execute(sa.text("UPDATE funder_enrollment_requests SET tenant_name='other'"))
            await session.commit()
        assert await requests.reconcile_requested_funders(sessions, authority) == {}


@pytest.mark.parametrize("count", [1, 100])
async def test_worker_claim_has_fixed_batch_and_no_scope_directory_scan(monkeypatch, count):
    async with operator_stack(monkeypatch) as (sessions, database, context, original, authority, _):
        async with sessions() as session:
            # Invalid captured identities must be blocked before extension I/O.
            await session.execute(
                sa.text("""INSERT INTO funder_enrollment_requests
                    (tenant_name,subject_key,period_start,environment,context)
                    SELECT 'budget-disposable',lpad(to_hex(i),64,'0'),:period,'test',CAST(:context AS jsonb)
                    FROM generate_series(1,:count) i"""),
                {"period": original.period_start, "count": count, "context": context.model_dump_json(by_alias=True)},
            )
            await session.commit()
        resolver = AsyncMock(side_effect=AssertionError("Malformed identities must not reach the extension"))
        monkeypatch.setattr(requests, "resolve_budget_primary_context", resolver)
        assert await requests.reconcile_requested_funders(sessions, authority) == {"blocked": min(count, 10)}
        resolver.assert_not_awaited()
        async with sessions() as session:
            assert await session.scalar(
                sa.text("SELECT count(*) FROM funder_enrollment_requests WHERE last_error IS NOT NULL")
            ) == min(count, 10)


async def test_worker_requires_recovery_role_before_claiming_requests(monkeypatch):
    async with operator_stack(monkeypatch) as (sessions, _, context, original, authority, _):
        await requests.request_funder_enrollment(sessions, context=context, period_start=original.period_start)
        async with sessions() as session:
            await session.execute(sa.text("SET SESSION AUTHORIZATION pg_monitor"))
            try:
                # Keep the real unprivileged database identity for membership.
                from contextlib import asynccontextmanager

                @asynccontextmanager
                async def unprivileged():
                    yield session

                with pytest.raises(PermissionError, match="Dedicated"):
                    await requests.reconcile_requested_funders(unprivileged, authority)
            finally:
                await session.execute(sa.text("RESET SESSION AUTHORIZATION"))
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT lease_token FROM funder_enrollment_requests")) is None


async def test_one_blocked_scope_does_not_starve_another_funder(monkeypatch):
    async with operator_stack(monkeypatch, opening_ledger=False) as (
        sessions,
        database,
        tenant,
        original,
        authority,
        _,
    ):
        context = scoped_context()
        await setup_scope(sessions, database, context)
        await historical_event(sessions, original, "2.50")
        async with database.begin() as conn:
            await conn.run_sync(upgrade_opening_ledger)
        async with sessions() as session:
            await session.execute(
                sa.text("""WITH outbox AS (
                    INSERT INTO persistence_outbox (handler,payload) VALUES ('record_llm_usage','{}') RETURNING id
                )
                INSERT INTO persistence_outbox_llm_usage (outbox_id,usage_budget_subject_key,usage_budget_period_start)
                SELECT id,:subject,:period FROM outbox"""),
                {"subject": canonical_budget_subject_key(context), "period": original.period_start},
            )
            await session.commit()
        await requests.request_funder_enrollment(sessions, context=context, period_start=original.period_start)
        await requests.request_funder_enrollment(sessions, context=tenant, period_start=original.period_start)
        assert await requests.reconcile_requested_funders(sessions, authority) == {"blocked": 1, "initialized": 1}
        current = await load_runtime_fence(sessions, context=tenant, instant=datetime.now(timezone.utc))
        assert (await authority.read(current)).settled_usd == Decimal("2.50")
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_enrollment_requests")) == 1


async def test_application_rollback_retains_pending_enrollment(monkeypatch):
    import importlib

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    async with operator_stack(monkeypatch) as (sessions, database, context, original, _, _):
        await requests.request_funder_enrollment(sessions, context=context, period_start=original.period_start)
        async with sessions() as session:
            before = await session.scalar(sa.text("SELECT to_jsonb(r) FROM funder_enrollment_requests r"))
        async with database.begin() as conn:

            def rollback_and_upgrade(sync):
                migration = importlib.import_module(
                    "agentflow_core.migrations.versions.0258_funder_enrollment_requests"
                )
                with Operations.context(MigrationContext.configure(sync)):
                    migration.downgrade()
                    migration.upgrade()

            await conn.run_sync(rollback_and_upgrade)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT to_jsonb(r) FROM funder_enrollment_requests r")) == before


async def test_product_path_uses_tenant_funder_without_inventing_a_product_cap_owner(monkeypatch):
    async with operator_stack(monkeypatch, opening_ledger=False) as (
        sessions,
        database,
        tenant,
        original,
        authority,
        _,
    ):
        context = tenant.model_copy(
            update={"override_path": (ScopeRef(provider=tenant.provider, scope_type="product", scope_id="qa-product"),)}
        )

        async def primary(*, principal, tenant_name, scope_path):
            return context if scope_path is not None else tenant

        register_budget_primary_context_provider(primary)
        await historical_event(sessions, original, "0.10")
        async with database.begin() as conn:
            await conn.run_sync(upgrade_opening_ledger)
        with pytest.raises(AuthorityUnavailable, match="Existing accounting requires recovery"):
            await ensure_runtime_fence(sessions, authority, context=context, instant=datetime.now(timezone.utc))
        assert await requests.reconcile_requested_funders(sessions, authority) == {"initialized": 1}
        current = await load_runtime_fence(sessions, context=context, instant=datetime.now(timezone.utc))
        assert (await authority.read(current)).settled_usd == Decimal("0.10")
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT cap_scope_id FROM funder_authorities")) is None


async def test_unused_funder_does_not_publish_a_competing_worker_request(monkeypatch):
    async with operator_stack(monkeypatch) as (sessions, database, _, _, authority, _):
        context = scoped_context()
        await setup_scope(sessions, database, context)
        request = requests.request_funder_enrollment
        calls = []

        async def worker_wins(*args, **kwargs):
            calls.append(kwargs)
            await request(*args, **kwargs)
            assert await requests.reconcile_requested_funders(sessions, authority) == {"initialized": 1}

        monkeypatch.setattr(requests, "request_funder_enrollment", worker_wins)
        current = await ensure_runtime_fence(sessions, authority, context=context, instant=datetime.now(timezone.utc))
        assert (await authority.read(current)).settled_usd == 0
        assert calls == []


async def test_preexisting_request_yields_to_an_in_progress_first_use(monkeypatch):
    async with operator_stack(monkeypatch) as (sessions, database, _, original, authority, _):
        context = scoped_context()
        await setup_scope(sessions, database, context)
        await requests.request_funder_enrollment(sessions, context=context, period_start=original.period_start)
        identity = replace(original, subject_key=canonical_budget_subject_key(context))
        async with authority.redis.lock(f"{identity.prefix}:first-use", timeout=15, thread_local=False):
            assert await requests.reconcile_requested_funders(sessions, authority) == {"blocked": 1}
            async with sessions() as session:
                assert await session.scalar(sa.text("SELECT count(*) FROM funder_authorities")) == 0
        current = await ensure_runtime_fence(sessions, authority, context=context, instant=datetime.now(timezone.utc))
        assert (await authority.read(current)).settled_usd == 0
        async with sessions() as session:
            await session.execute(sa.text("UPDATE funder_enrollment_requests SET next_run_at=now()"))
            await session.commit()
        assert await requests.reconcile_requested_funders(sessions, authority) == {"existing": 1}


@pytest.mark.parametrize("registered", [True, False])
async def test_normal_worker_provisions_only_registered_missing_scoped_policies(monkeypatch, registered):
    async with operator_stack(monkeypatch, opening_ledger=False) as (sessions, database, _, original, authority, _):
        template = f"qa-{uuid.uuid4().hex}"
        context = scoped_context().model_copy(update={"policy_template_id": template})
        await setup_scope(sessions, database, context)
        if registered:
            register_budget_policy_template_default(template, BudgetPolicyDocument(monthly_cap_usd="137"))
        fence = replace(original, subject_key=canonical_budget_subject_key(context))
        await historical_event(sessions, fence, "0.10")
        async with database.begin() as conn:
            await conn.run_sync(upgrade_opening_ledger)
        await requests.request_funder_enrollment(sessions, context=context, period_start=original.period_start)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_enrollment_requests")) == 1
        monkeypatch.setattr(worker, "reconcile_user_counters", AsyncMock(return_value=True))
        token = worker._authority.set(authority)
        try:
            result = await worker.handle_funder_hourly_reconciliation("budget-disposable", {})
        finally:
            worker._authority.reset(token)
        assert result["scoped_enrollment"] == {"initialized" if registered else "blocked": 1}
        if registered:
            current = await load_runtime_fence(sessions, context=context, instant=datetime.now(timezone.utc))
            assert current.cap_usd == 25
            assert (await authority.read(current)).settled_usd == Decimal("0.10")
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_enrollment_requests")) == (
                0 if registered else 1
            )
            if registered:
                assert (
                    await session.scalar(
                        sa.text("SELECT policy_id FROM budget_policy_active WHERE policy_id=:template"),
                        {"template": template},
                    )
                    == template
                )
            else:
                assert (
                    await session.scalar(
                        sa.text("SELECT count(*) FROM budget_policy_versions WHERE policy_id=:template"),
                        {"template": template},
                    )
                    == 0
                )
                assert (
                    await session.scalar(
                        sa.text(
                            "SELECT count(*) FROM funder_authorities "
                            "WHERE subject_key=:subject AND period_start=:period"
                        ),
                        {"subject": fence.subject_key, "period": fence.period_start},
                    )
                    == 0
                )
                assert await session.scalar(sa.text("SELECT sum(total_cost_usd) FROM llm_usage_events")) == Decimal(
                    "0.10"
                )
                assert await session.scalar(sa.text("SELECT last_error FROM funder_enrollment_requests"))
