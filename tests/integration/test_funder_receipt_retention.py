"""Closed-period cleanup must preserve balances, replay safety and late corrections."""

from datetime import datetime, timezone
from decimal import Decimal
import importlib
import uuid

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from agentflow_core.budget.funder_authority import AuthorityUnavailable, RetiredAuthority
from agentflow_core.budget.funder_delivery import deliver_funder_events
from agentflow_core.budget.funder_period_retirement import retire_closed_funder_receipts
from agentflow_core.budget.funder_rebuild import rebuild_funder
from tests.fixtures.funder_redis_scripts import around_redis_scripts
from tests.integration.test_durable_attempt_evidence import record
from tests.integration.test_funder_recovery import enroll, expire_operator_lease, recovery_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
OLD = datetime(2020, 1, 15, tzinfo=timezone.utc)


class OldClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return OLD if tz is not None else OLD.replace(tzinfo=None)


async def upgrade(database):
    migration = importlib.import_module("agentflow_core.migrations.versions.0394_funder_receipt_retention")

    def run(sync):
        context = MigrationContext.configure(sync)
        with context.begin_transaction(), Operations.context(context):
            migration.upgrade()

    async with database.connect() as connection:
        await connection.run_sync(run)
        await connection.commit()
        migration = importlib.import_module("agentflow_core.migrations.versions.0418_member_journal_retention")
        await connection.run_sync(run)
        await connection.commit()


async def test_terminal_cleanup_retains_balance_replay_and_late_correction(monkeypatch):
    from tests.integration.test_durable_attempt_evidence import defer_usage_projection

    defer_usage_projection(monkeypatch)
    from redis.exceptions import ConnectionError

    from agentflow_core.billing.usage_adjustments import LlmUsageAdjustment, insert_llm_usage_adjustment_in_session
    from agentflow_core.budget import user_redis
    from agentflow_core.budget.funder_admission import admit_prepared_attempt
    from agentflow_core.budget.run_budget import RunCounter, RunRedisCounter
    from agentflow_core.budget.user_reconciliation import reconcile_runs, reconcile_users
    from agentflow_core.budget.user_redis import UserCounter, UserRedisCounter
    from agentflow_core.llm import model_dispatch
    from agentflow_core.plugins.budget_context import RunBudget
    from agentflow_core.usage_contracts.llm_usage_outbox import LlmUsageOutboxPayload
    from tests.integration import test_funder_admission as admission_tests
    from tests.integration.test_durable_attempt_evidence import insert_llm_usage_event_in_session

    async with recovery_stack(monkeypatch, retirement_certificates=False, period_start=OLD.date().replace(day=1)) as (
        sessions,
        db,
        context,
        fence,
        authority,
    ):
        await upgrade(db)
        with monkeypatch.context() as clock:
            clock.setattr(model_dispatch, "datetime", OldClock)
            clock.setattr(admission_tests, "datetime", OldClock)
            budget = RunBudget(run_id=uuid.uuid4().hex, cap_usd=Decimal("5"))
            attempt = await admission_tests.prepared(context, run_budget=budget)
            await admit_prepared_attempt(sessions, authority, attempt, fence)
            assert await record(attempt)
        assert await deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id) == 1
        users, runs = UserRedisCounter(authority.redis), RunRedisCounter(authority.redis)
        user = UserCounter(fence.shard, fence.period_start, "qa")
        run = RunCounter(fence.shard, budget.run_id)
        assert await authority.redis.hexists(user.prefix + ":attempts", attempt.attempt_id)
        assert await authority.redis.hexists(run.prefix + ":attempts", attempt.attempt_id)
        await expire_operator_lease(sessions)
        target = await rebuild_funder(sessions, authority, fence, actor="qa", reason="closed period certificate")
        assert await retire_closed_funder_receipts(sessions, authority) == "staged"
        from agentflow_core.budget import funder_period_retirement as retirement

        run_script = retirement._run_script

        async def lost_delete_reply(authority_arg, script, keys, args):
            await run_script(authority_arg, script, keys, args)
            if script == retirement._DELETE:
                raise AuthorityUnavailable("lost deletion reply")

        with monkeypatch.context() as fault:
            fault.setattr(retirement, "_run_script", lost_delete_reply)
            with pytest.raises(AuthorityUnavailable, match="lost deletion reply"):
                await retire_closed_funder_receipts(sessions, authority)

        async def lost_member_publish_reply(script, keys, args, run):
            assert db.pool.checkedout() == 0
            result = await run()
            if script == user_redis._PUBLISH:
                raise ConnectionError("lost member publication reply")
            return result

        with monkeypatch.context() as fault:
            restore = around_redis_scripts(fault, authority, lost_member_publish_reply)
            with pytest.raises(AuthorityUnavailable, match="snapshot publication unavailable"):
                for _ in range(5):
                    await retire_closed_funder_receipts(sessions, authority)
        restore()
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT completed_at FROM funder_period_retirements")) is None
        for _ in range(5):
            result = await retire_closed_funder_receipts(sessions, authority)
            if result == "completed":
                break
        assert result == "completed"
        # Populated upgrade from a binary that completed only funder cleanup.
        from agentflow_core.budget import user_reconciliation

        with monkeypatch.context() as legacy:
            legacy.setattr(user_reconciliation, "_RETIRED_JOURNAL_SQL", "false")
            assert await reconcile_users(
                sessions, authority, tenant_id=attempt.tenant_id, shard=fence.shard, period_start=fence.period_start
            )
            assert await reconcile_runs(sessions, authority, tenant_id=attempt.tenant_id, shard=fence.shard)
        async with sessions() as session:
            original_completed = await session.scalar(sa.text("SELECT completed_at FROM funder_period_retirements"))
        migration = importlib.import_module("agentflow_core.migrations.versions.0418_member_journal_retention")

        def migrate(sync, operation):
            context = MigrationContext.configure(sync)
            with context.begin_transaction(), Operations.context(context):
                getattr(migration, operation)()

        async with db.connect() as connection:
            await connection.run_sync(lambda sync: migrate(sync, "downgrade"))
            await connection.commit()
            await connection.run_sync(lambda sync: migrate(sync, "upgrade"))
            await connection.commit()
        assert await authority.redis.hexists(user.prefix + ":attempts", attempt.attempt_id)
        assert await retire_closed_funder_receipts(sessions, authority) == "completed"
        async with sessions() as session:
            receipt = (
                await session.execute(sa.text("SELECT completed_at,member_compacted_at FROM funder_period_retirements"))
            ).one()
            assert receipt.completed_at == original_completed
            assert receipt.member_compacted_at is not None
        for projection, counter in ((users, user), (runs, run)):
            assert (await projection.read(counter))[1:] == (Decimal("0.25"), 0)
            assert not await authority.redis.hexists(counter.prefix + ":attempts", attempt.attempt_id)
        for _ in range(2):
            assert await reconcile_users(
                sessions, authority, tenant_id=attempt.tenant_id, shard=fence.shard, period_start=fence.period_start
            )
            assert await reconcile_runs(sessions, authority, tenant_id=attempt.tenant_id, shard=fence.shard)
            for projection, counter in ((users, user), (runs, run)):
                assert (await projection.read(counter))[1:] == (Decimal("0.25"), 0)
                assert not await authority.redis.hexists(counter.prefix + ":attempts", attempt.attempt_id)
                assert await authority.redis.pttl(counter.prefix + ":attempts") == -1
        assert not await authority.redis.exists(target.attempt_key(uuid.UUID(attempt.attempt_id)))
        assert not await authority.redis.exists(fence.attempt_key(uuid.UUID(attempt.attempt_id)))
        state = await authority.read(target)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (Decimal("0.25"), 0, 0)
        assert await authority.redis.pttl(target.state_key) == -1
        assert await authority.redis.pttl(f"{target.prefix}:recovery") == -1
        with pytest.raises(RetiredAuthority):
            await authority.release(target, uuid.UUID(attempt.attempt_id), "a" * 64, "b" * 64)
        assert await record(attempt)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_delivery_events")) == 1
        assert await deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id) == 0
        # A late actual correction is retained in SQL, reopens recovery, and is
        # incorporated exactly once without resurrecting old receipt keys.
        async with sessions() as session:
            payload = await session.scalar(
                sa.text("SELECT payload FROM persistence_outbox WHERE handler='record_llm_usage'")
            )
            await insert_llm_usage_event_in_session(session, LlmUsageOutboxPayload.decode(payload))
            await session.commit()
            usage = await session.scalar(
                sa.text("SELECT id FROM llm_usage_events WHERE provider_attempt_id=:attempt"),
                {"attempt": uuid.UUID(attempt.attempt_id)},
            )
            adjustment = LlmUsageAdjustment(
                uuid.uuid4().hex, str(usage), Decimal("0.10"), "qa", "late actual", datetime.now(timezone.utc)
            )
            assert await insert_llm_usage_adjustment_in_session(session, adjustment)
            await session.commit()
            assert await session.scalar(sa.text("SELECT status FROM funder_authorities")) == "retired"
        # A post-certificate outcome is never compacted, even before the next worker reopens the funder.
        assert await reconcile_users(
            sessions, authority, tenant_id=attempt.tenant_id, shard=fence.shard, period_start=fence.period_start
        )
        assert await reconcile_runs(sessions, authority, tenant_id=attempt.tenant_id, shard=fence.shard)
        for projection, counter in ((users, user), (runs, run)):
            assert (await projection.read(counter))[1:] == (Decimal("0.35"), 0)
            assert await authority.redis.hexists(counter.prefix + ":attempts", attempt.attempt_id)
        assert await retire_closed_funder_receipts(sessions, authority) == "reopened"
        recovered = await rebuild_funder(sessions, authority, target, actor="qa", reason="late actual")
        assert (await authority.read(recovered)).settled_usd == Decimal("0.35")
        for projection, counter in ((users, user), (runs, run)):
            assert (await projection.read(counter))[1:] == (Decimal("0.35"), 0)
            assert await authority.redis.hexists(counter.prefix + ":attempts", attempt.attempt_id)
        assert await deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id) == 0


async def test_active_old_hold_and_current_period_are_never_retired(monkeypatch):
    from agentflow_core.budget.funder_admission import admit_prepared_attempt
    from agentflow_core.budget.run_budget import RunCounter, RunRedisCounter
    from agentflow_core.budget.user_reconciliation import reconcile_runs, reconcile_users
    from agentflow_core.budget.user_redis import UserCounter, UserRedisCounter
    from agentflow_core.llm import model_dispatch
    from agentflow_core.plugins.budget_context import RunBudget
    from tests.integration import test_funder_admission as admission_tests

    async with recovery_stack(monkeypatch, retirement_certificates=False, period_start=OLD.date().replace(day=1)) as (
        sessions,
        db,
        context,
        fence,
        authority,
    ):
        await upgrade(db)
        with monkeypatch.context() as clock:
            clock.setattr(model_dispatch, "datetime", OldClock)
            clock.setattr(admission_tests, "datetime", OldClock)
            budget = RunBudget(run_id=uuid.uuid4().hex, cap_usd=Decimal("5"))
            attempt = await admission_tests.prepared(context, run_budget=budget)
            await admit_prepared_attempt(sessions, authority, attempt, fence)
        assert await retire_closed_funder_receipts(sessions, authority) == "idle"
        assert await authority.redis.exists(fence.attempt_key(uuid.UUID(attempt.attempt_id))) == 1
        state = await authority.read(fence)
        assert (state.reserved_usd, state.active_attempts) == (1, 1)
        assert await reconcile_users(
            sessions, authority, tenant_id=attempt.tenant_id, shard=fence.shard, period_start=fence.period_start
        )
        user = UserCounter(fence.shard, fence.period_start, "qa")
        assert (await UserRedisCounter(authority.redis).read(user))[1:] == (0, 1)
        assert await authority.redis.hexists(user.prefix + ":attempts", attempt.attempt_id)
        assert await reconcile_runs(sessions, authority, tenant_id=attempt.tenant_id, shard=fence.shard)
        run = RunCounter(fence.shard, budget.run_id)
        assert (await RunRedisCounter(authority.redis).read(run))[1:] == (0, 0)
        assert await authority.redis.hexists(run.prefix + ":attempts", attempt.attempt_id)
        assert await authority.redis.pttl(fence.attempt_key(uuid.UUID(attempt.attempt_id))) == -1
        from agentflow_core.budget.funder_period_retirement import _DELETE
        from agentflow_core.budget.funder_rebuild import _run_script

        with pytest.raises(AuthorityUnavailable, match="active"):
            await _run_script(
                authority,
                _DELETE,
                [fence.state_key, fence.attempt_key(uuid.UUID(attempt.attempt_id))],
                [str(fence.generation)],
            )
        assert await authority.redis.exists(fence.attempt_key(uuid.UUID(attempt.attempt_id))) == 1
    async with recovery_stack(monkeypatch, retirement_certificates=False) as (sessions, db, context, fence, authority):
        await upgrade(db)
        attempt = await enroll(sessions, authority, fence, context)
        assert await retire_closed_funder_receipts(sessions, authority) == "idle"
        assert (await authority.read(fence)).active_attempts == 1
        assert await authority.redis.exists(fence.attempt_key(uuid.UUID(attempt.attempt_id))) == 1


async def test_opening_adjustment_reopens_closed_period_and_missing_redis_recovers(monkeypatch):
    from agentflow_core.billing.usage_adjustments import LlmUsageAdjustment, insert_llm_usage_adjustment_in_session

    async with recovery_stack(
        monkeypatch,
        retirement_certificates=False,
        period_start=OLD.date().replace(day=1),
        opening_amounts=(("0.25", "qa"),),
    ) as (sessions, db, _, fence, authority):
        await upgrade(db)
        assert await retire_closed_funder_receipts(sessions, authority) == "staged"
        # SQL closure survives Redis loss; cleanup refuses to infer empty spend
        # and schedules the ordinary ledger reconstruction instead.
        await authority.redis.delete(fence.state_key)
        with pytest.raises(AuthorityUnavailable, match="missing"):
            await retire_closed_funder_receipts(sessions, authority)
        recovered = await rebuild_funder(sessions, authority, fence, actor="qa", reason="lost closed state")
        assert (await authority.read(recovered)).settled_usd == Decimal("0.25")
        for _ in range(5):
            if await retire_closed_funder_receipts(sessions, authority) == "completed":
                break
        # Re-close the new audited generation, then exercise opening (unbound
        # historical) corrections rather than the bound delivery trigger.
        assert await retire_closed_funder_receipts(sessions, authority) == "staged"
        async with sessions() as session:
            usage = await session.scalar(sa.text("SELECT usage_event_id FROM budget_opening_usage"))
            adjustment = LlmUsageAdjustment(
                uuid.uuid4().hex, str(usage), Decimal("0.10"), "qa", "late opening actual", datetime.now(timezone.utc)
            )
            assert await insert_llm_usage_adjustment_in_session(session, adjustment)
            await session.commit()
            assert await session.scalar(sa.text("SELECT status FROM funder_authorities")) == "rebuilding"
        target = await rebuild_funder(sessions, authority, recovered, actor="qa", reason="late opening actual")
        assert (await authority.read(target)).settled_usd == Decimal("0.35")
        from agentflow_core.budget.user_redis import UserCounter, UserRedisCounter

        _, user_settled, user_reserved = await UserRedisCounter(authority.redis).read(
            UserCounter(target.shard, target.period_start, "qa")
        )
        assert (user_settled, user_reserved) == (Decimal("0.35"), 0)
        for _ in range(5):
            result = await retire_closed_funder_receipts(sessions, authority)
            if result == "completed":
                break
        assert result == "completed"
        assert (await authority.read(target)).settled_usd == Decimal("0.35")
