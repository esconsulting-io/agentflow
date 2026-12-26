"""Hourly reconciliation uses durable admission evidence, never reporting totals."""

from dataclasses import replace
from decimal import Decimal
import uuid

import pytest
import sqlalchemy as sa

from agentflow_core.budget.funder_delivery import deliver_funder_events, fence_from_row
from tests.integration.test_funder_recovery import enroll, expire_operator_lease, record, recovery_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_reconciliation_repairs_lost_state_and_keeps_unknown_exposure(monkeypatch):
    from agentflow_core.budget.funder_reconciliation import reconcile_due_funders, reconcile_funder

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        await record(await enroll(sessions, authority, fence, context))
        await enroll(sessions, authority, fence, context)
        assert await deliver_funder_events(sessions, authority, tenant_id="budget-disposable") == 1
        await expire_operator_lease(sessions)
        await authority.redis.delete(fence.state_key)
        assert await reconcile_funder(sessions, authority, fence) == "checkpointed"
        assert await reconcile_due_funders(sessions, authority) == {"recovered": 1}
        async with sessions() as session:
            row = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
            assert await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_evidence")) == 2
        current = fence_from_row(row)
        assert current.generation != fence.generation
        state = await authority.read(current)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (Decimal("0.25"), 1, 1)


async def test_pending_delivery_is_not_misclassified_as_drift(monkeypatch):
    from agentflow_core.budget.funder_reconciliation import reconcile_funder

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        await record(await enroll(sessions, authority, fence, context))
        assert await reconcile_funder(sessions, authority, fence) == "busy"
        assert (await authority.read(fence)).reserved_usd == 1
        assert await deliver_funder_events(sessions, authority, tenant_id="budget-disposable") == 1
        assert await reconcile_funder(sessions, authority, fence) == "matched"


async def test_reconciliation_repairs_drift_without_repricing_or_changing_history(monkeypatch):
    from agentflow_core.budget.funder_reconciliation import reconcile_due_funders, reconcile_funder

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        await record(await enroll(sessions, authority, fence, context))
        await deliver_funder_events(sessions, authority, tenant_id="budget-disposable")
        await expire_operator_lease(sessions)
        async with sessions() as session:
            before = (
                await session.execute(sa.text("SELECT evidence_digest,phase FROM provider_attempt_evidence"))
            ).all()
        await authority.redis.hset(fence.state_key, "settled", "0")
        assert await reconcile_funder(sessions, authority, fence) == "checkpointed"
        assert await reconcile_due_funders(sessions, authority) == {"recovered": 1}
        async with sessions() as session:
            row = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
            assert (
                await session.execute(sa.text("SELECT evidence_digest,phase FROM provider_attempt_evidence"))
            ).all() == before
        assert (await authority.read(fence_from_row(row))).settled_usd == Decimal("0.25")


@pytest.mark.parametrize("healthy_backlog", [0, 12])
async def test_hourly_recovery_restarts_its_expired_checkpoint_without_losing_exposure(monkeypatch, healthy_backlog):
    from agentflow_core.budget.funder_enrollment import enroll_funder
    from agentflow_core.budget.funder_reconciliation import reconcile_due_funders, reconcile_funder
    from agentflow_core.budget.identity import canonical_budget_subject_key
    from tests.integration.test_durable_attempt_evidence import scope

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        await enroll(sessions, authority, fence, context)
        await expire_operator_lease(sessions)
        await authority.redis.delete(fence.state_key)
        assert await reconcile_funder(sessions, authority, fence) == "checkpointed"
        await expire_operator_lease(sessions)
        async with sessions() as session:
            # An unsuccessful recovery has a retry timestamp. Healthy funders
            # with no audit timestamp must not displace the blocked funder.
            await session.execute(sa.text("UPDATE funder_authorities SET reconciled_at=now()-interval '59 minutes'"))
            await session.commit()
        healthy = []
        try:
            for _ in range(healthy_backlog):
                other_context = scope(uuid.uuid4().hex, independent=True)
                other = replace(fence, subject_key=canonical_budget_subject_key(other_context), generation=uuid.uuid4())
                healthy.append(other)
                await enroll_funder(
                    sessions, authority, other, context=other_context, actor="qa", reason="healthy audit backlog"
                )
            first = {"checkpointed": 1}
            second = {"recovered": 1}
            if healthy_backlog:
                first["matched"] = 9
                second["matched"] = 3
            assert await reconcile_due_funders(sessions, authority) == first
            assert await reconcile_due_funders(sessions, authority) == second
            async with sessions() as session:
                row = (
                    (
                        await session.execute(
                            sa.text("SELECT * FROM funder_authorities WHERE subject_key=:subject"),
                            {"subject": fence.subject_key},
                        )
                    )
                    .mappings()
                    .one()
                )
            state = await authority.read(fence_from_row(row))
            assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (0, 1, 1)
            for other in healthy:
                state = await authority.read(other)
                assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (0, 0, 0)
        finally:
            keys = [key for other in healthy async for key in authority.redis.scan_iter(match=f"{other.prefix}:*")]
            if keys:
                await authority.redis.delete(*keys)


async def test_failed_funder_gets_retry_timestamp_without_aborting_the_batch(monkeypatch):
    from agentflow_core.budget import funder_reconciliation as reconciliation
    from agentflow_core.budget.funder_authority import AuthorityUnavailable

    async with recovery_stack(monkeypatch) as (sessions, _, _, _, authority):

        async def unavailable(*args):
            raise AuthorityUnavailable("Redis unavailable")

        monkeypatch.setattr(reconciliation, "reconcile_funder", unavailable)
        assert await reconciliation.reconcile_due_funders(sessions, authority) == {"unavailable": 1}
        async with sessions() as session:
            assert (
                await session.scalar(
                    sa.text(
                        "SELECT reconciled_at BETWEEN now()-interval '60 minutes' AND now()-interval '58 minutes' "
                        "FROM funder_authorities"
                    )
                )
                is True
            )


async def test_unacknowledged_member_outcomes_block_rebuild_until_both_baselines_publish(monkeypatch):
    from unittest.mock import AsyncMock
    import uuid

    from agentflow_core.budget import funder_rebuild
    from agentflow_core.budget.funder_admission import admit_prepared_attempt
    from agentflow_core.budget.funder_authority import AuthorityUnavailable
    from agentflow_core.budget.funder_delivery import deliver_funder_events
    from agentflow_core.budget.funder_rebuild import rebuild_funder
    from agentflow_core.budget.run_budget import RunCounter, RunRedisCounter
    from agentflow_core.budget.user_redis import UserCounter, UserRedisCounter
    from agentflow_core.plugins.budget_context import RunBudget
    from tests.integration.test_funder_admission import prepared
    from tests.integration.test_funder_recovery import expire_operator_lease

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        budget = RunBudget(run_id=uuid.uuid4().hex, cap_usd=Decimal("5"))
        attempt = await prepared(context, run_budget=budget)
        await admit_prepared_attempt(sessions, authority, attempt, fence)
        await record(attempt)
        users = UserRedisCounter(authority.redis)
        runs = RunRedisCounter(authority.redis)
        user = UserCounter(fence.shard, fence.period_start, "qa")
        run = RunCounter(fence.shard, budget.run_id)
        assert (await users.read(user))[1:] == (0, 1)
        assert (await runs.read(run))[1:] == (0, 1)
        await expire_operator_lease(sessions)
        with monkeypatch.context() as raced:
            raced.setattr(funder_rebuild, "reconcile_runs", AsyncMock(return_value=False))
            with pytest.raises(AuthorityUnavailable, match="Run baseline changed"):
                await rebuild_funder(sessions, authority, fence, actor="qa", reason="member receipt race")
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT status FROM funder_authorities")) == "rebuilding"
            assert await session.scalar(sa.text("SELECT replay_cutoff FROM funder_authorities")) == 0
            run_id = await session.scalar(sa.text("SELECT run_id FROM funder_rebuild_runs WHERE completed_at IS NULL"))
        with pytest.raises(AuthorityUnavailable):
            await authority.read(fence)
        target = await rebuild_funder(
            sessions, authority, fence, actor="qa", reason="member receipt retry", resume_run_id=run_id
        )
        assert (await authority.read(target)).settled_usd == Decimal("0.25")
        assert (await users.read(user))[1:] == (Decimal("0.25"), 0)
        assert (await runs.read(run))[1:] == (Decimal("0.25"), 0)
        assert await deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id) == 0
        assert (await users.read(user))[1:] == (Decimal("0.25"), 0)
        assert (await runs.read(run))[1:] == (Decimal("0.25"), 0)
