"""Historical cutover and later corrections on disposable PostgreSQL/Redis."""

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
import os
import uuid

import pytest
import sqlalchemy as sa

from framework.budget.funder_authority import AuthorityUnavailable, FunderFence, FunderRedisAuthority
from framework.budget.funder_cutover import cutover_funder
from framework.budget.funder_delivery import fence_from_row
from framework.budget.funder_reconciliation import reconcile_due_funders
from framework.budget.identity import TenantShardIdentity, canonical_budget_subject_key
from framework.database.migration_models import BudgetPolicyActive, BudgetPolicyVersion, LLMUsageEvent
from tests.integration.test_durable_attempt_evidence import arm, isolated_attempts, scope

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@asynccontextmanager
async def cutover_stack(monkeypatch, *, user_cap=None, legacy_cutoff=True, tenant_funder=False):
    async with isolated_attempts(monkeypatch, legacy_cutoff=legacy_cutoff) as (sessions, database):
        from framework.budget.policy import BudgetPolicyDocument
        from framework.budget.policy_store import ensure_budget_policy_in_session

        async with database.begin() as conn:
            for table in (BudgetPolicyVersion.__table__, BudgetPolicyActive.__table__):
                await conn.run_sync(lambda sync, table=table: table.create(sync))
        async with sessions() as session:
            await ensure_budget_policy_in_session(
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
            from framework.budget.providers import tenant_budget_context

            context = tenant_budget_context("budget-disposable")
        else:
            context = scope(uuid.uuid4().hex, independent=True)
        fence = FunderFence(
            TenantShardIdentity.from_tenant_database(
                environment=f"test-{uuid.uuid4().hex}" if tenant_funder else "test",
                tenant_database="budget-disposable",
            ),
            canonical_budget_subject_key(context),
            datetime.now(timezone.utc).date().replace(day=1),
            uuid.uuid4(),
            "a" * 64,
            Decimal("100"),
        )
        async with FunderRedisAuthority.connect(os.environ["BUDGET_TEST_REDIS_URL"], max_connections=2) as authority:
            try:
                yield sessions, database, context, fence, authority
            finally:
                keys = [key async for key in authority.redis.scan_iter(match=f"{fence.prefix}:*")]
                if keys:
                    await authority.redis.delete(*keys)


async def historical_event(sessions, fence, amount, *, user_id=None):
    from framework.billing.execution_charges import BillableLineItem, ExecutionCharge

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


@pytest.mark.parametrize(
    "guardrails",
    [
        {"counter_rules": {"team": {"counter_kind": "team", "selector": {"team_id": "qa"}, "monthly_cap_usd": "10"}}},
    ],
)
async def test_cutover_and_enabled_policy_edits_refuse_unsupported_guardrails(monkeypatch, guardrails):
    from framework.budget.policy import BudgetPolicyDocument
    from framework.budget.policy_store import (
        BudgetPolicyConflictError,
        append_budget_policy_version_in_session,
        ensure_budget_policy_in_session,
    )

    async with cutover_stack(monkeypatch) as (sessions, _, _, fence, authority):
        document = BudgetPolicyDocument(monthly_cap_usd="100", **guardrails)
        async with sessions() as session:
            await ensure_budget_policy_in_session(session, policy_id="guarded", default_document=document)
            await session.commit()
        with pytest.raises(AuthorityUnavailable, match="one primary funder"):
            await cutover_funder(
                sessions,
                authority,
                fence,
                actor="qa",
                reason="guardrail test",
                writers_quiesced=True,
                policy_template_id="guarded",
            )
        async with sessions() as session:
            with pytest.raises(BudgetPolicyConflictError, match="one primary funder"):
                await append_budget_policy_version_in_session(
                    session,
                    policy_id="default",
                    document=document,
                    expected_lock_version=1,
                    updated_by_user_id="qa",
                )
            await session.rollback()
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_authorities")) == 0
            assert (
                await session.scalar(
                    sa.text("SELECT active_version FROM budget_policy_active WHERE policy_id='default'")
                )
                == 1
            )


async def test_cutover_preserves_history_and_recovers_a_later_signed_correction(monkeypatch):
    from framework.billing.usage_adjustments import LlmUsageAdjustment, insert_llm_usage_adjustment_in_session

    async with cutover_stack(monkeypatch) as (sessions, database, _, fence, authority):
        event_id = await historical_event(sessions, fence, "10.250000001")
        async with sessions() as session:
            before = await session.scalar(sa.text("SELECT to_jsonb(u) FROM llm_usage_events u"))
        target = await cutover_funder(
            sessions, authority, fence, actor="qa", reason="historical current month", writers_quiesced=True
        )
        assert database.pool.checkedout() == 0
        assert (await authority.read(target)).settled_usd == Decimal("10.25000001")
        assert (
            await cutover_funder(
                sessions, authority, fence, actor="qa", reason="idempotent retry", writers_quiesced=True
            )
            == target
        )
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
            assert row["status"] == "rebuilding" and row["legacy_dirty"]
        assert await reconcile_due_funders(sessions, authority) == {"recovered": 1}
        async with sessions() as session:
            row = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
            assert await session.scalar(sa.text("SELECT to_jsonb(u) FROM llm_usage_events u")) == before
            assert await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_evidence")) == 0
        assert (await authority.read(fence_from_row(row))).settled_usd == Decimal("10.00")


async def test_cutover_refuses_unknown_historical_attempt_instead_of_granting_headroom(monkeypatch):
    async with cutover_stack(monkeypatch) as (sessions, _, context, fence, authority):
        await arm(context)
        with pytest.raises(AuthorityUnavailable, match="unresolved"):
            await cutover_funder(
                sessions, authority, fence, actor="qa", reason="unknown exposure", writers_quiesced=True
            )
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_authorities")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_evidence")) == 1


async def test_cutover_rejects_stale_policy_cap_before_provisioning(monkeypatch):
    from dataclasses import replace

    async with cutover_stack(monkeypatch) as (sessions, _, _, fence, authority):
        with pytest.raises(AuthorityUnavailable, match="current budget policy"):
            await cutover_funder(
                sessions,
                authority,
                replace(fence, cap_usd=Decimal("200")),
                actor="qa",
                reason="stale operator manifest",
                writers_quiesced=True,
            )
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_authorities")) == 0


@pytest.mark.parametrize("manifest_cap", ["25.50", "50"])
async def test_scoped_cutover_reads_current_override_instead_of_trusting_operator_cap(monkeypatch, manifest_cap):
    from dataclasses import replace

    from framework.database.migration_models import ScopedConfigOverrideModel
    from framework.extensions.budget_context import (
        ScopedBudgetFundingDefinition,
        register_scoped_budget_funding_resolver,
        restore_budget_contributions,
        snapshot_budget_contributions,
    )
    from framework.plugins.contracts import ScopeRef

    snapshot = snapshot_budget_contributions()
    try:
        async with cutover_stack(monkeypatch) as (sessions, database, context, fence, authority):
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
            call = cutover_funder(
                sessions,
                authority,
                replace(fence, cap_usd=Decimal(manifest_cap)),
                actor="qa",
                reason="verified scoped cutover",
                writers_quiesced=True,
                has_cap_override=True,
                cap_scope=owner,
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


async def test_concurrent_legacy_charge_invalidates_cutoff_before_authority_can_open(monkeypatch):
    from framework.budget import funder_rebuild

    async with cutover_stack(monkeypatch) as (sessions, _, _, fence, authority):
        await historical_event(sessions, fence, "10")
        run_script = funder_rebuild._run_script

        async def late_ledger(authority_arg, script, keys, args):
            if script == funder_rebuild._BEGIN:
                await historical_event(sessions, fence, "2")
            await run_script(authority_arg, script, keys, args)

        monkeypatch.setattr(funder_rebuild, "_run_script", late_ledger)
        with pytest.raises(AuthorityUnavailable, match="certification"):
            await cutover_funder(
                sessions, authority, fence, actor="qa", reason="late old writer", writers_quiesced=True
            )
        with pytest.raises(AuthorityUnavailable):
            await authority.read(fence)
        monkeypatch.setattr(funder_rebuild, "_run_script", run_script)
        assert await reconcile_due_funders(sessions, authority) == {"recovered": 1}
        async with sessions() as session:
            row = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
        assert (await authority.read(fence_from_row(row))).settled_usd == 12
