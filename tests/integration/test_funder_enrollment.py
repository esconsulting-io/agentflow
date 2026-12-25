"""Enrollment preserves frozen opening charges and later corrections on PostgreSQL/Redis."""

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
import os
import uuid

import pytest
import sqlalchemy as sa

from agentflow_core.budget.funder_authority import AuthorityUnavailable, FunderFence, FunderRedisAuthority
from agentflow_core.budget.funder_delivery import fence_from_row
from agentflow_core.budget.funder_enrollment import enroll_funder
from agentflow_core.budget.funder_reconciliation import reconcile_due_funders
from agentflow_core.budget.identity import TenantShardIdentity, canonical_budget_subject_key
from agentflow_core.database.migration_models import BudgetPolicyActive, BudgetPolicyVersion, LLMUsageEvent
from tests.fixtures.funder_redis_scripts import around_redis_scripts
from tests.integration.test_durable_attempt_evidence import isolated_attempts, scope, upgrade_opening_ledger

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@asynccontextmanager
async def enrollment_stack(
    monkeypatch,
    *,
    opening_amounts=(),
    user_cap=None,
    legacy_cutoff=True,
    tenant_funder=False,
    opening_ledger=True,
):
    async with isolated_attempts(monkeypatch, legacy_cutoff=legacy_cutoff) as (sessions, database):
        from agentflow_core.budget.policy import BudgetPolicyDocument
        from agentflow_core.budget.policy_store import ensure_budget_policy_in_session

        async with database.begin() as conn:
            for table in (BudgetPolicyVersion.__table__, BudgetPolicyActive.__table__):
                await conn.run_sync(lambda sync, table=table: table.create(sync))
        async with sessions() as session:
            policy = await ensure_budget_policy_in_session(
                session,
                policy_id="default",
                default_document=BudgetPolicyDocument(
                    monthly_cap_usd=Decimal("100"),
                    user_budget_enabled=user_cap is not None,
                    user_monthly_cap_usd=user_cap,
                ),
            )
            await session.commit()
        if tenant_funder:
            from agentflow_core.budget.providers import tenant_budget_context

            context = tenant_budget_context("budget-disposable")
        else:
            context = scope(uuid.uuid4().hex, independent=True)
        fence = FunderFence(
            TenantShardIdentity.from_tenant_database(
                environment="test",
                tenant_database="budget-disposable",
            ),
            canonical_budget_subject_key(context),
            datetime.now(timezone.utc).date().replace(day=1),
            uuid.uuid4(),
            policy.digest,
            Decimal("100"),
        )
        for amount in opening_amounts:
            value, user_id = amount if isinstance(amount, tuple) else (amount, None)
            await historical_event(sessions, fence, value, user_id=user_id)
        if opening_ledger:
            async with database.begin() as conn:
                await conn.run_sync(upgrade_opening_ledger)
        async with FunderRedisAuthority.connect(os.environ["BUDGET_TEST_REDIS_URL"], max_connections=2) as authority:
            try:
                yield sessions, database, context, fence, authority
            finally:
                keys = [key async for key in authority.redis.scan_iter(match=f"{fence.prefix}:*")]
                if keys:
                    await authority.redis.delete(*keys)


async def historical_event(sessions, fence, amount, *, user_id=None):
    from agentflow_core.usage_contracts.execution_charges import BillableLineItem, ExecutionCharge

    charge = ExecutionCharge(
        source="provider_receipt",
        source_reference="qa:historical-receipt",
        lines=(
            BillableLineItem(
                meter="request_total",
                quantity=Decimal(1),
                unit="request",
                unit_size=Decimal(1),
                unit_price=Decimal(amount),
                amount=Decimal(amount),
            ),
        ),
        total=Decimal(amount),
    )
    async with sessions() as session:
        event_id = await session.scalar(
            sa.insert(LLMUsageEvent)
            .values(
                tenant_name="budget-disposable",
                principal_type="human" if user_id is not None else "system",
                user_id=user_id,
                provider="openai",
                model_name="old-model",
                pricing_version="historical",
                total_cost_usd=Decimal(amount),
                budget_subject_key=fence.subject_key,
                budget_period_start=fence.period_start,
                accounting_contract_version=1,
                usage_event_digest="a" * 64,
                billable_line_items=[line.to_payload() for line in charge.lines],
                charge_source=charge.source,
                charge_currency="USD",
                charge_digest=charge.digest,
                charge_source_reference=charge.source_reference,
                installation_id="qa",
                billing_scope_id="qa",
                credential_version_id="qa",
            )
            .returning(LLMUsageEvent.id)
        )
        await session.commit()
    return event_id


async def test_enrollment_preserves_exact_history_and_rebuilds_signed_correction(monkeypatch):
    from agentflow_core.billing.usage_adjustments import LlmUsageAdjustment, insert_llm_usage_adjustment_in_session

    async with enrollment_stack(monkeypatch, opening_amounts=("10.250000001",)) as (
        sessions,
        database,
        context,
        fence,
        authority,
    ):
        async with sessions() as session:
            event_id, before = (await session.execute(sa.text("SELECT id,to_jsonb(u) FROM llm_usage_events u"))).one()
        target = await enroll_funder(sessions, authority, fence, context=context, actor="qa", reason="saved charges")
        assert database.pool.checkedout() == 0
        assert (await authority.read(target)).settled_usd == Decimal("10.25000001")
        assert await reconcile_due_funders(sessions, authority) == {"matched": 1}
        assert await enroll_funder(sessions, authority, fence, context=context, actor="qa", reason="retry") == target
        adjustment = LlmUsageAdjustment(
            uuid.uuid4().hex,
            str(event_id),
            Decimal("-0.250000001"),
            "qa",
            "provider correction",
            datetime.now(timezone.utc),
        )
        async with sessions() as session:
            assert await insert_llm_usage_adjustment_in_session(session, adjustment)
            await session.commit()
            row = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
            assert row["status"] == "rebuilding" and row["opening_revision"] == 1
        assert await reconcile_due_funders(sessions, authority) == {"recovered": 1}
        async with sessions() as session:
            row = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
            assert await session.scalar(sa.text("SELECT to_jsonb(u) FROM llm_usage_events u")) == before
            assert await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_evidence")) == 0
        state = await authority.read(fence_from_row(row))
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (Decimal("10"), 0, 0)


async def test_opening_adjustment_during_rebuild_cannot_certify_stale_headroom(monkeypatch):
    from agentflow_core.budget import funder_rebuild

    async with enrollment_stack(monkeypatch, opening_amounts=("10",)) as (sessions, _, context, fence, authority):
        applied = False

        async def late_adjustment(script, _keys, _args, run):
            nonlocal applied
            if script == funder_rebuild._BEGIN and not applied:
                applied = True
                async with sessions() as session:
                    await session.execute(
                        sa.text("""
                        INSERT INTO llm_usage_adjustments
                            (adjustment_key,usage_event_id,amount_usd,currency,actor_id,reason,adjustment_digest)
                        SELECT 'late-opening',id,2,'USD','qa','provider receipt',repeat('a',64) FROM llm_usage_events
                    """)
                    )
                    await session.commit()
            return await run()

        around_redis_scripts(monkeypatch, authority, late_adjustment)
        with pytest.raises(AuthorityUnavailable, match="certification"):
            await enroll_funder(sessions, authority, fence, context=context, actor="qa", reason="late correction")
        with pytest.raises(AuthorityUnavailable):
            await authority.read(fence)
        assert await reconcile_due_funders(sessions, authority) == {"recovered": 1}
        async with sessions() as session:
            row = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
            runs = (
                await session.execute(
                    sa.text(
                        "SELECT opening_revision,opening_settled_usd,checksum FROM funder_rebuild_runs ORDER BY epoch"
                    )
                )
            ).all()
        assert len(runs) == 2 and runs[0].opening_revision == 0 and runs[1].opening_revision == 1
        assert runs[1].opening_settled_usd == Decimal("12")
        assert (await authority.read(fence_from_row(row))).settled_usd == Decimal("12")


async def test_enrollment_refuses_stale_policy_or_wrong_subject_without_creating_authority(monkeypatch):
    from dataclasses import replace

    async with enrollment_stack(monkeypatch) as (sessions, _, context, fence, authority):
        with pytest.raises(AuthorityUnavailable, match="current budget policy"):
            await enroll_funder(
                sessions,
                authority,
                replace(fence, cap_usd=Decimal("200")),
                context=context,
                actor="qa",
                reason="stale cap",
            )
        with pytest.raises(AuthorityUnavailable, match="does not own"):
            await enroll_funder(
                sessions,
                authority,
                replace(fence, subject_key="f" * 64),
                context=context,
                actor="qa",
                reason="wrong owner",
            )
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_authorities")) == 0


@pytest.mark.parametrize("manifest_cap", ["25.50", "50"])
async def test_enrollment_revalidates_scoped_cap_owner_under_lock(monkeypatch, manifest_cap):
    from dataclasses import replace

    from agentflow_core.budget.contributions import (
        ScopedBudgetFundingDefinition,
        register_scoped_budget_funding_resolver,
        restore_budget_contributions,
        snapshot_budget_contributions,
    )
    from agentflow_core.database.migration_models import ScopedConfigOverrideModel
    from agentflow_core.plugins.contracts import ScopeRef

    snapshot = snapshot_budget_contributions()
    try:
        async with enrollment_stack(monkeypatch) as (sessions, database, context, fence, authority):
            owner = ScopeRef(provider="fabrikam", scope_type="account", scope_id=context.funder_subject.subject_id)
            async with database.begin() as conn:
                await conn.run_sync(lambda sync: ScopedConfigOverrideModel.__table__.create(sync))
                await conn.execute(
                    sa.insert(ScopedConfigOverrideModel).values(
                        provider=owner.provider,
                        scope_type=owner.scope_type,
                        scope_id=owner.scope_id,
                        override_document={"budget": {"cap": "25.50"}},
                    )
                )

            def resolve(*, scope, document):
                assert scope == owner
                return ScopedBudgetFundingDefinition((context.funder_subject,), "default", Decimal(document["cap"]))

            register_scoped_budget_funding_resolver("fabrikam", resolve)
            owned_context = context.model_copy(
                update={
                    "override_path": (owner,),
                    "allowance_override_scope": owner,
                    "allowance_override_usd": Decimal("25.50"),
                    "allowance_source_version": "revision1",
                }
            )
            call = enroll_funder(
                sessions,
                authority,
                replace(fence, cap_usd=Decimal(manifest_cap)),
                context=owned_context,
                actor="qa",
                reason="verified scoped funding",
            )
            if manifest_cap == "25.50":
                target = await call
                assert (await authority.read(target)).available_usd == Decimal("25.50")
            else:
                with pytest.raises(AuthorityUnavailable, match="current scoped funding"):
                    await call
                async with sessions() as session:
                    assert await session.scalar(sa.text("SELECT count(*) FROM funder_authorities")) == 0
    finally:
        restore_budget_contributions(snapshot)
