"""User admission consumes Redis state, not historical ledger queries."""

import asyncio
from decimal import Decimal
import uuid

import pytest
import sqlalchemy as sa

from framework.budget.funder_admission import admit_prepared_attempt
from framework.budget.funder_authority import AuthorityUnavailable, ReservationDenied
from framework.budget.user_redis import UserCounter, UserRedisCounter
from tests.integration.test_funder_admission import prepared
from tests.integration.test_funder_recovery import recovery_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_user_baseline_rounds_legacy_receipts_without_changing_ledger(monkeypatch):
    from framework.budget.user_reconciliation import reconcile_users

    amount = Decimal("0.1234567891234567890123456789")
    async with recovery_stack(monkeypatch, opening_amounts=((str(amount), "qa"),)) as (
        sessions,
        _,
        _,
        fence,
        authority,
    ):
        assert await reconcile_users(
            sessions, authority, tenant_id="budget-disposable", shard=fence.shard, period_start=fence.period_start
        )
        counter = UserCounter(fence.shard, fence.period_start, "qa")
        assert (await UserRedisCounter(authority.redis).read(counter))[1:] == (Decimal("0.12345679"), 0)
        async with sessions() as session:
            assert (
                await session.scalar(sa.text("SELECT total_cost_usd FROM llm_usage_events WHERE user_id='qa'"))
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


async def test_incomplete_rebuilt_user_snapshot_preserves_live_capacity(monkeypatch):
    # A staging hash can expire between chunks and be recreated with just its last page.
    async with recovery_stack(monkeypatch) as (_, _, _, fence, authority):
        counter = UserCounter(fence.shard, fence.period_start, "qa")
        users = UserRedisCounter(authority.redis)
        assert await users.publish(counter, expected_revision=await users.revision(counter), balances={}, attempts={})
        await users.reserve(counter, uuid.uuid4(), "a" * 64, Decimal(1), Decimal(1))
        before = await users.read(counter)
        redis_eval = authority.redis.eval

        async def expire_first_page(script, key_count, *args):
            if key_count == 7:
                staged_balances = args[4]
                await authority.redis.pexpire(staged_balances, 0)
                await authority.redis.hset(staged_balances, "last-page-member", '["0","0"]')
            return await redis_eval(script, key_count, *args)

        monkeypatch.setattr(authority.redis, "eval", expire_first_page)
        assert not await users.publish(
            counter, expected_revision=before[0], balances={counter.member_key: (Decimal(2), Decimal(0))}, attempts={}
        )
        assert await users.read(counter) == before
        with pytest.raises(ReservationDenied):
            await users.reserve(counter, uuid.uuid4(), "b" * 64, Decimal(1), Decimal(1))


async def test_user_admission_never_reads_historical_ledger(monkeypatch):
    async with recovery_stack(monkeypatch, user_cap=Decimal("10")) as (sessions, database, context, fence, authority):
        attempt = await prepared(context)

        def reject_ledger_read(_connection, _cursor, statement, _parameters, _context, _many):
            assert "llm_usage_events" not in statement.lower(), "Admission read the historical ledger"
            assert "user_budget:" not in str(_parameters), "Admission serialized on the user budget lock"

        sa.event.listen(database.sync_engine, "before_cursor_execute", reject_ledger_read)
        try:
            await admit_prepared_attempt(sessions, authority, attempt, fence)
        finally:
            sa.event.remove(database.sync_engine, "before_cursor_execute", reject_ledger_read)


async def test_delivery_worker_recovers_missing_user_projection_without_losing_charge(monkeypatch):
    from config import settings as config
    from framework.workers import funder_recovery_worker as worker
    from tests.integration.test_durable_attempt_evidence import record

    async with recovery_stack(monkeypatch) as (sessions, database, context, fence, authority):
        counter = UserCounter(fence.shard, fence.period_start, "qa")
        users = UserRedisCounter(authority.redis)
        attempt = await prepared(context)
        await admit_prepared_attempt(sessions, authority, attempt, fence)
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
