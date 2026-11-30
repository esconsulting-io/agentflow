"""A funded installation retains historic spend and late corrections when it retires legacy writers."""

from decimal import Decimal

import pytest
import sqlalchemy as sa

from tests.integration.test_durable_attempt_evidence import arm, isolated_attempts, scope, upgrade_opening_ledger
from tests.integration.test_funder_enrollment import enrollment_stack, historical_event

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_upgrade_freezes_history_and_fences_late_corrections(monkeypatch):
    async with enrollment_stack(monkeypatch, opening_ledger=False) as (sessions, database, _, fence, _):
        event_id = await historical_event(sessions, fence, "0.125")
        async with database.begin() as conn:
            await conn.execute(
                sa.text("""
                INSERT INTO funder_authorities (tenant_name,environment,subject_key,period_start,
                    shard_key,generation,policy_digest,cap_usd,status)
                VALUES ('budget-disposable','test',:subject,:period,:shard,:generation,:digest,10,'active')
            """),
                {
                    "subject": fence.subject_key,
                    "period": fence.period_start,
                    "shard": fence.shard.tenant_shard_key,
                    "generation": fence.generation,
                    "digest": fence.policy_digest,
                },
            )
            await conn.run_sync(upgrade_opening_ledger)
        async with database.begin() as conn:
            assert await conn.scalar(sa.text("SELECT usage_event_id FROM budget_opening_usage")) == event_id
            rev = await conn.scalar(sa.text("SELECT opening_revision FROM funder_authorities"))
            await conn.execute(
                sa.text("""
                INSERT INTO llm_usage_adjustments
                    (adjustment_key,usage_event_id,amount_usd,currency,actor_id,reason,adjustment_digest)
                VALUES ('late-receipt',:event,-0.025,'USD','operator','provider reconciliation',:digest)
            """),
                {"event": event_id, "digest": "b" * 64},
            )
            assert (await conn.execute(sa.text("SELECT opening_revision,status FROM funder_authorities"))).one() == (
                rev + 1,
                "rebuilding",
            )
            assert await conn.scalar(
                sa.text("""
                SELECT u.total_cost_usd+a.amount_usd FROM budget_opening_usage o
                  JOIN llm_usage_events u ON u.id=o.usage_event_id
                  JOIN llm_usage_adjustments a ON a.usage_event_id=u.id
            """)
            ) == Decimal("0.100")
        with pytest.raises(sa.exc.DBAPIError, match="enrolled attempt"):
            await historical_event(sessions, fence, "0.050")
        unaccounted = await historical_event(sessions, fence, "0")
        with pytest.raises(sa.exc.DBAPIError, match="requires an accounted receipt"):
            async with database.begin() as conn:
                await conn.execute(
                    sa.text("""
                    INSERT INTO llm_usage_adjustments
                        (adjustment_key,usage_event_id,amount_usd,currency,actor_id,reason,adjustment_digest)
                    VALUES ('unbound-charge',:event,0.05,'USD','operator','late charge',:digest)
                    """),
                    {"event": unaccounted, "digest": "c" * 64},
                )


async def test_unresolved_unbound_dispatch_aborts_upgrade_without_releasing_it(monkeypatch):
    async with isolated_attempts(monkeypatch) as (sessions, database):
        await arm(scope("unresolved-before-upgrade"))
        with pytest.raises(sa.exc.DBAPIError, match="Resolve unbound provider exposure"):
            async with database.begin() as conn:
                await conn.run_sync(upgrade_opening_ledger)
        async with sessions() as session:
            assert (
                await session.scalar(
                    sa.text("SELECT count(*) FROM provider_attempt_evidence WHERE phase='dispatchable'")
                )
                == 1
            )
            assert await session.scalar(sa.text("SELECT to_regclass('budget_opening_receipts')")) is None


async def test_retained_hold_blocks_cutover_until_real_receipt_then_enters_opening_ledger(monkeypatch):
    from framework.billing.provider_dispatch_attempt import record_provider_dispatch_unknown
    from framework.services import outbox_service
    from tests.integration.test_durable_attempt_evidence import record

    async with enrollment_stack(monkeypatch, opening_ledger=False) as (_, database, context, fence, _):
        attempt = await arm(context, ceiling=Decimal("1"))
        await record_provider_dispatch_unknown(attempt, reason="Receipt pending")
        async with database.begin() as conn:
            await conn.execute(
                sa.text("""
                INSERT INTO funder_authorities (tenant_name,environment,subject_key,period_start,
                    shard_key,generation,policy_digest,cap_usd,status,track_legacy)
                VALUES ('budget-disposable','test',:subject,:period,:shard,:generation,:digest,10,'active',true)
            """),
                {
                    "subject": fence.subject_key,
                    "period": fence.period_start,
                    "shard": fence.shard.tenant_shard_key,
                    "generation": fence.generation,
                    "digest": fence.policy_digest,
                },
            )
            await conn.execute(
                sa.text("""
                INSERT INTO historical_exposure_holds (attempt_id,tenant_name,environment,subject_key,period_start,
                    generation,evidence_digest,exposure_usd,actor,reason,approval_reference)
                SELECT p.attempt_id,p.tenant_name,a.environment,a.subject_key,a.period_start,a.generation,
                    p.evidence_digest,1,'operator','pending provider receipt','test-review'
                FROM provider_attempt_evidence p JOIN funder_authorities a ON a.subject_key=p.budget_subject_key
                    AND a.period_start=p.budget_period_start WHERE p.attempt_id=:attempt
            """),
                {"attempt": attempt.attempt_id},
            )
        with pytest.raises(sa.exc.DBAPIError, match="Settle retained historical exposure"):
            async with database.begin() as conn:
                await conn.run_sync(upgrade_opening_ledger)
        await record(attempt, context=context)
        assert await outbox_service.drain_outbox(limit=1) == 1
        async with database.begin() as conn:
            await conn.run_sync(upgrade_opening_ledger)
            assert await conn.scalar(
                sa.text("""
                SELECT sum(u.total_cost_usd) FROM budget_opening_usage o
                JOIN llm_usage_events u ON u.id=o.usage_event_id
            """)
            ) == Decimal("0.25")
            assert await conn.scalar(sa.text("SELECT count(*) FROM historical_exposure_holds")) == 1
