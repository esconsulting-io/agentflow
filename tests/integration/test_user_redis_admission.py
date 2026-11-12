"""User admission consumes Redis state, not historical ledger queries."""

import asyncio
from decimal import Decimal
import uuid

import pytest
import sqlalchemy as sa

from framework.budget.funder_admission import admit_prepared_attempt
from framework.budget.funder_authority import AuthorityUnavailable, ReservationDenied
from framework.budget.funder_delivery import deliver_funder_events
from framework.budget.user_redis import UserCounter, UserRedisCounter
from tests.integration.test_funder_admission import prepared
from tests.integration.test_funder_recovery import recovery_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_user_baseline_rounds_legacy_receipts_without_changing_ledger(monkeypatch):
    from framework.budget.user_reconciliation import reconcile_users
    from tests.integration.test_funder_cutover import historical_event

    async with recovery_stack(monkeypatch) as (sessions, _, _, fence, authority):
        amount = Decimal("0.1234567891234567890123456789")
        event = await historical_event(sessions, fence, str(amount), user_id="qa")
        assert await reconcile_users(
            sessions, authority, tenant_id="budget-disposable", shard=fence.shard, period_start=fence.period_start
        )
        counter = UserCounter(fence.shard, fence.period_start, "qa")
        assert (await UserRedisCounter(authority.redis).read(counter))[1:] == (Decimal("0.12345679"), 0)
        async with sessions() as session:
            assert (
                await session.scalar(sa.text("SELECT total_cost_usd FROM llm_usage_events WHERE id=:id"), {"id": event})
                == amount
            )


async def test_user_redis_concurrency_settlement_and_stale_reconciliation(monkeypatch):
    async with recovery_stack(monkeypatch) as (_, _, _, fence, authority):
        counter = UserCounter(fence.shard, fence.period_start, uuid.uuid4().hex)
        users = UserRedisCounter(authority.redis)
        try:
            assert await users.publish(
                counter, expected_revision=await users.revision(counter), balances={}, attempts={}
            )
            ids = [uuid.uuid4() for _ in range(20)]
            results = await asyncio.gather(
                *(users.reserve(counter, attempt, "a" * 64, Decimal(1), Decimal(5)) for attempt in ids),
                return_exceptions=True,
            )
            assert results.count("applied") == 5
            assert sum(isinstance(result, ReservationDenied) for result in results) == 15
            revision, settled, reserved = await users.read(counter)
            assert (settled, reserved) == (Decimal(0), Decimal(5))
            admitted = ids[results.index("applied")]
            assert await users.outcome(counter, admitted, "a" * 64, 1, Decimal("0.25")) == "applied"
            assert await users.outcome(counter, admitted, "a" * 64, 1, Decimal("0.25")) == "existing"
            assert not await users.publish(counter, expected_revision=revision, balances={}, attempts={})
            _, settled, reserved = await users.read(counter)
            assert (settled, reserved) == (Decimal("0.25"), Decimal(4))
            assert (
                await users.reserve(counter, uuid.uuid4(), "b" * 64, Decimal(1), Decimal(1), enforce=False)
                == "applied_over_cap"
            )
            assert (await users.read(counter))[2] == Decimal(5)
            assert await users.outcome(counter, admitted, "a" * 64, 2, Decimal("0.10")) == "applied"
            assert await users.outcome(counter, admitted, "a" * 64, 1, Decimal("0.25")) == "existing"
            assert (await users.read(counter))[1:] == (Decimal("0.10"), Decimal(5))
        finally:
            keys = [key async for key in authority.redis.scan_iter(match=counter.prefix + ":*")]
            if keys:
                await authority.redis.delete(*keys)


async def test_user_admission_never_reads_historical_ledger(monkeypatch):
    async with recovery_stack(monkeypatch, user_cap=Decimal("10")) as (sessions, database, context, fence, authority):
        attempt = await prepared(context)

        def reject_ledger_read(_connection, _cursor, statement, _parameters, _context, _many):
            assert "llm_usage_events" not in statement.lower(), "Admission read the historical ledger"
            assert "user_budget:" not in str(_parameters), "Admission serialized on the user budget lock"

        sa.event.listen(database.sync_engine, "before_cursor_execute", reject_ledger_read)
        try:
            assert await admit_prepared_attempt(sessions, authority, attempt, fence)
        finally:
            sa.event.remove(database.sync_engine, "before_cursor_execute", reject_ledger_read)


async def test_observe_mode_settles_user_redis_and_enabling_needs_no_repair(monkeypatch):
    from tests.integration.test_durable_attempt_evidence import record

    async with recovery_stack(monkeypatch, user_cap=Decimal("0.10")) as (sessions, _, context, fence, authority):
        counter = UserCounter(fence.shard, fence.period_start, "qa")
        users = UserRedisCounter(authority.redis)
        first = await prepared(context)
        assert await admit_prepared_attempt(sessions, authority, first, fence, enforce=False)
        assert (await users.read(counter))[1:] == (0, 1)
        await record(first)
        assert await deliver_funder_events(sessions, authority, tenant_id=first.tenant_id) == 1
        assert (await users.read(counter))[1:] == (Decimal("0.25"), 0)
        denied = await prepared(context)
        with pytest.raises(ReservationDenied, match="user_capacity"):
            await admit_prepared_attempt(sessions, authority, denied, fence, enforce=True)
        await deliver_funder_events(sessions, authority, tenant_id=first.tenant_id)
        async with sessions() as session:
            await session.execute(sa.text("UPDATE user_budget_config SET monthly_budget_usd=2 WHERE user_id='qa'"))
            await session.commit()
        assert await admit_prepared_attempt(sessions, authority, await prepared(context), fence)
        assert (await users.read(counter))[1:] == (Decimal("0.25"), 1)


async def test_delivery_worker_recovers_missing_user_projection_without_losing_charge(monkeypatch):
    from config import settings as config
    from framework.workers import funder_recovery_worker as worker
    from tests.integration.test_durable_attempt_evidence import record

    async with recovery_stack(monkeypatch) as (sessions, database, context, fence, authority):
        counter = UserCounter(fence.shard, fence.period_start, "qa")
        users = UserRedisCounter(authority.redis)
        attempt = await prepared(context)
        assert await admit_prepared_attempt(sessions, authority, attempt, fence)
        await record(attempt)
        await authority.redis.delete(counter.prefix + ":users")
        with pytest.raises(AuthorityUnavailable):
            await users.read(counter)
        monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
        monkeypatch.setattr(worker, "get_async_session", sessions)
        token = worker._authority.set(authority)
        original_eval = authority.redis.eval

        async def no_database_lease(*args, **kwargs):
            assert database.pool.checkedout() == 0
            return await original_eval(*args, **kwargs)

        monkeypatch.setattr(authority.redis, "eval", no_database_lease)
        try:
            assert await worker.handle_funder_settlement_delivery(attempt.tenant_id, {}) == {"delivered": 1}
            assert (await users.read(counter))[1:] == (Decimal("0.25"), 0)
            assert not await authority.redis.exists(counter.prefix + ":recovery")
            assert await worker.handle_funder_settlement_delivery(attempt.tenant_id, {}) == {"delivered": 0}
            assert (await users.read(counter))[1:] == (Decimal("0.25"), 0)
        finally:
            worker._authority.reset(token)
