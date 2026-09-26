"""Hourly reconciliation uses durable admission evidence, never reporting totals."""

from decimal import Decimal

import pytest
import sqlalchemy as sa

from framework.budget.funder_delivery import deliver_funder_events, fence_from_row
from tests.integration.test_funder_recovery import enroll, expire_operator_lease, record, recovery_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_reconciliation_repairs_lost_state_and_keeps_unknown_exposure(monkeypatch):
    from framework.budget.funder_reconciliation import reconcile_due_funders, reconcile_funder

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        await record(await enroll(sessions, authority, fence, context))
        await enroll(sessions, authority, fence, context)
        assert await deliver_funder_events(sessions, authority, tenant_id="es268-disposable") == 1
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
    from framework.budget.funder_reconciliation import reconcile_funder

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        await record(await enroll(sessions, authority, fence, context))
        assert await reconcile_funder(sessions, authority, fence) == "busy"
        assert (await authority.read(fence)).reserved_usd == 1
        assert await deliver_funder_events(sessions, authority, tenant_id="es268-disposable") == 1
        assert await reconcile_funder(sessions, authority, fence) == "matched"


async def test_reconciliation_repairs_drift_without_repricing_or_changing_history(monkeypatch):
    from framework.budget.funder_reconciliation import reconcile_due_funders, reconcile_funder

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        await record(await enroll(sessions, authority, fence, context))
        await deliver_funder_events(sessions, authority, tenant_id="es268-disposable")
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


async def test_hourly_recovery_restarts_its_expired_checkpoint_without_losing_exposure(monkeypatch):
    from framework.budget.funder_reconciliation import reconcile_due_funders, reconcile_funder

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        await enroll(sessions, authority, fence, context)
        await expire_operator_lease(sessions)
        await authority.redis.delete(fence.state_key)
        assert await reconcile_funder(sessions, authority, fence) == "checkpointed"
        await expire_operator_lease(sessions)
        assert await reconcile_due_funders(sessions, authority) == {"checkpointed": 1}
        assert await reconcile_due_funders(sessions, authority) == {"recovered": 1}
        async with sessions() as session:
            row = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
        state = await authority.read(fence_from_row(row))
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (0, 1, 1)


async def test_failed_funder_gets_retry_timestamp_without_aborting_the_batch(monkeypatch):
    from framework.budget import funder_reconciliation as reconciliation
    from framework.budget.funder_authority import AuthorityUnavailable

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
