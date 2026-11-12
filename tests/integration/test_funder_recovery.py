"""Recovery contracts on disposable PostgreSQL and real Redis; no provider calls."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
import os
import uuid

import pytest
import sqlalchemy as sa

from framework.budget.funder_authority import AuthorityUnavailable, FunderFence, FunderRedisAuthority
from framework.budget.funder_delivery import deliver_funder_events, enroll_funder_attempt_in_session
from framework.budget.funder_rebuild import initialize_funder, rebuild_funder
from framework.budget.identity import TenantShardIdentity, canonical_budget_subject_key_for
from tests.integration.test_durable_attempt_evidence import arm, isolated_attempts, record, scope

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_completed_resume_cannot_overwrite_later_charges(monkeypatch):
    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        async with sessions() as session:
            run_id = await session.scalar(sa.text("SELECT run_id FROM funder_rebuild_runs"))
        attempt = await enroll(sessions, authority, fence, context)
        await record(attempt)
        assert await deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id) == 1
        resumed = await rebuild_funder(
            sessions, authority, fence, actor="qa", reason="lost open reply", resume_run_id=run_id
        )
        assert (await authority.read(resumed)).settled_usd == Decimal("0.25")
        await expire_operator_lease(sessions)
        with pytest.raises(AuthorityUnavailable, match="cannot reuse"):
            await rebuild_funder(sessions, authority, fence, actor="qa", reason="invalid initialize", initial=True)


async def test_outcome_committing_after_rebuild_cutoff_delivers_to_new_generation(monkeypatch):
    from framework.budget import funder_rebuild as rebuild

    async with recovery_stack(monkeypatch) as (sessions, database, context, fence, authority):
        attempt = await enroll(sessions, authority, fence, context)
        await expire_operator_lease(sessions)
        run_script = rebuild._run_script

        async def commit_after_cutoff(authority_arg, script, keys, args):
            assert database.pool.checkedout() == 0
            if script == rebuild._BEGIN:
                await record(attempt)
            await run_script(authority_arg, script, keys, args)

        monkeypatch.setattr(rebuild, "_run_script", commit_after_cutoff)
        target = await rebuild_funder(sessions, authority, fence, actor="qa", reason="concurrent outcome")
        state = await authority.read(target)
        assert (state.settled_usd, state.reserved_usd) == (0, 1)
        assert await deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id) == 1
        state = await authority.read(target)
        assert (state.settled_usd, state.reserved_usd) == (Decimal("0.25"), 0)


async def test_lost_rebuild_page_reply_replays_without_duplication(monkeypatch):
    from framework.budget import funder_rebuild as rebuild

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        attempt = await enroll(sessions, authority, fence, context)
        await record(attempt)
        await expire_operator_lease(sessions)
        run_script = rebuild._run_script

        async def lost_page_reply(authority_arg, script, keys, args):
            await run_script(authority_arg, script, keys, args)
            if script == rebuild._PAGE:
                raise AuthorityUnavailable("lost page reply")

        monkeypatch.setattr(rebuild, "_run_script", lost_page_reply)
        with pytest.raises(AuthorityUnavailable, match="lost page"):
            await rebuild_funder(sessions, authority, fence, actor="qa", reason="page reply loss")
        async with sessions() as session:
            run_id = await session.scalar(sa.text("SELECT run_id FROM funder_rebuild_runs ORDER BY epoch DESC LIMIT 1"))
        monkeypatch.setattr(rebuild, "_run_script", run_script)
        target = await rebuild_funder(sessions, authority, fence, actor="qa", reason="resume", resume_run_id=run_id)
        state = await authority.read(target)
        assert (state.settled_usd, state.reserved_usd) == (Decimal("0.25"), 0)


async def test_recovery_rejects_wrong_tenant_before_io(monkeypatch):
    from framework.budget.funder_delivery import recover_funder_reservations

    async with recovery_stack(monkeypatch) as (sessions, _, _, _, authority):
        with pytest.raises(ValueError, match="active tenant"):
            await deliver_funder_events(sessions, authority, tenant_id="different-tenant")
        with pytest.raises(ValueError, match="active tenant"):
            await recover_funder_reservations(sessions, tenant_id="different-tenant")


async def test_unprivileged_session_cannot_rebuild(monkeypatch):
    from framework.budget.funder_rebuild import require_recovery_role

    async with recovery_stack(monkeypatch) as (sessions, _, _, _, _), sessions() as session:
        # The disposable test login is a superuser; use a built-in read-only
        # session identity to exercise the real membership query, not a mock.
        await session.execute(sa.text("SET SESSION AUTHORIZATION pg_monitor"))
        try:
            with pytest.raises(PermissionError, match="Dedicated"):
                await require_recovery_role(session)
        finally:
            await session.execute(sa.text("RESET SESSION AUTHORIZATION"))


async def test_expired_operator_cannot_block_active_state(monkeypatch):
    from framework.budget.funder_rebuild import _BEGIN, _run_script

    async with recovery_stack(monkeypatch) as (_, _, _, fence, authority):
        before = await authority.read(fence)
        with pytest.raises(AuthorityUnavailable, match="expired"):
            await _run_script(
                authority,
                _BEGIN,
                [f"{fence.prefix}:recovery", fence.state_key, f"{fence.prefix}:expired-build"],
                [999, str(uuid.uuid4()), str(uuid.uuid4()), 1, "unused"],
            )
        assert await authority.read(fence) == before


@pytest.mark.parametrize("batch_size", [1, 100])
async def test_delivery_database_work_does_not_grow_per_attempt(monkeypatch, batch_size):
    async with recovery_stack(monkeypatch) as (sessions, database, context, fence, authority):
        for _ in range(batch_size):
            await record(await enroll(sessions, authority, fence, context))
        statements = []

        def count_statement(_conn, _cursor, statement, _parameters, _context, _many):
            statements.append(statement)

        sa.event.listen(database.sync_engine, "before_cursor_execute", count_statement)
        try:
            assert await deliver_funder_events(sessions, authority, tenant_id="budget-disposable") == batch_size
        finally:
            sa.event.remove(database.sync_engine, "before_cursor_execute", count_statement)
        # One claim + one bulk acknowledgement, each with one local timeout setup.
        assert len(statements) == 4
        assert (await authority.read(fence)).settled_usd == Decimal("0.25") * batch_size


async def test_committed_outcome_reaches_redis_once_and_rebuild_preserves_unknown(monkeypatch):
    async with isolated_attempts(monkeypatch) as (sessions, database):
        context = scope(uuid.uuid4().hex, independent=True)
        fence = FunderFence(
            shard=TenantShardIdentity.from_tenant_database(environment="test", tenant_database="budget-disposable"),
            subject_key=canonical_budget_subject_key_for(context.funder_subject, context_provider=context.provider),
            period_start=datetime.now(timezone.utc).date().replace(day=1),
            generation=uuid.uuid4(),
            policy_digest="a" * 64,
            cap_usd=Decimal("10"),
        )
        async with FunderRedisAuthority.connect(os.environ["BUDGET_TEST_REDIS_URL"], max_connections=2) as authority:
            try:
                await initialize_funder(sessions, authority, fence, actor="qa", reason="isolated test")
                attempts = [await arm(context, ceiling=Decimal("1")), await arm(context, ceiling=Decimal("1"))]
                for attempt in attempts:
                    async with sessions() as session:
                        evidence = await enroll_funder_attempt_in_session(
                            session, tenant_id=attempt.tenant_id, attempt_id=uuid.UUID(attempt.attempt_id), fence=fence
                        )
                        await session.commit()
                    await authority.reserve(fence, uuid.UUID(attempt.attempt_id), evidence, Decimal("1"))
                await record(attempts[0])
                assert database.pool.checkedout() == 0
                assert await deliver_funder_events(sessions, authority, tenant_id="budget-disposable") == 1
                assert await deliver_funder_events(sessions, authority, tenant_id="budget-disposable") == 0
                state = await authority.read(fence)
                assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (Decimal("0.25"), 1, 1)
                await authority.redis.delete(fence.state_key)
                with pytest.raises(AuthorityUnavailable):
                    await authority.read(fence)
                async with sessions() as session:
                    await session.execute(
                        sa.text("UPDATE funder_authorities SET lease_until=now()-interval '1 second'")
                    )
                    await session.commit()
                rebuilt = await rebuild_funder(sessions, authority, fence, actor="qa", reason="lost state")
                with pytest.raises(AuthorityUnavailable):
                    await authority.read(fence)
                state = await authority.read(rebuilt)
                assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (Decimal("0.25"), 1, 1)
                async with sessions() as session:
                    assert await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_evidence")) == 2
            finally:
                keys = [key async for key in authority.redis.scan_iter(match=f"{fence.prefix}:*")]
                if keys:
                    await authority.redis.delete(*keys)


@asynccontextmanager
async def recovery_stack(monkeypatch, *, user_cap=None, legacy_cutoff=True):
    async with isolated_attempts(monkeypatch, pool_size=2, legacy_cutoff=legacy_cutoff) as (sessions, database):
        from framework.budget.policy import BudgetPolicyDocument
        from framework.budget.policy_store import ensure_budget_policy_in_session
        from framework.database.migration_models import BudgetPolicyActive, BudgetPolicyVersion, UserBudgetConfig

        async with database.begin() as connection:
            for table in (BudgetPolicyVersion.__table__, BudgetPolicyActive.__table__, UserBudgetConfig.__table__):
                await connection.run_sync(lambda sync, table=table: table.create(sync))
        async with sessions() as session:
            await ensure_budget_policy_in_session(
                session,
                policy_id="default",
                default_document=BudgetPolicyDocument(
                    monthly_cap_usd=Decimal("1000"),
                    user_budget_enabled=user_cap is not None,
                    user_monthly_cap_usd=Decimal("100") if user_cap is not None else None,
                ),
            )
            if user_cap is not None:
                await session.execute(sa.insert(UserBudgetConfig).values(user_id="qa", monthly_budget_usd=user_cap))
            await session.commit()
        context = scope(uuid.uuid4().hex, independent=True)
        fence = FunderFence(
            TenantShardIdentity.from_tenant_database(environment="test", tenant_database="budget-disposable"),
            canonical_budget_subject_key_for(context.funder_subject, context_provider=context.provider),
            datetime.now(timezone.utc).date().replace(day=1),
            uuid.uuid4(),
            "a" * 64,
            Decimal("1000"),
        )
        async with FunderRedisAuthority.connect(os.environ["BUDGET_TEST_REDIS_URL"], max_connections=2) as authority:
            try:
                await initialize_funder(sessions, authority, fence, actor="qa", reason="disposable fixture")
                from framework.budget.user_reconciliation import reconcile_runs, reconcile_users

                await reconcile_users(
                    sessions,
                    authority,
                    tenant_id="budget-disposable",
                    shard=fence.shard,
                    period_start=fence.period_start,
                )
                await reconcile_runs(sessions, authority, tenant_id="budget-disposable", shard=fence.shard)
                yield sessions, database, context, fence, authority
            finally:
                keys = [key async for key in authority.redis.scan_iter(match=f"{fence.prefix}:*")]
                from framework.budget.run_budget import RunCounter
                from framework.budget.user_redis import UserCounter

                prefix = UserCounter(fence.shard, fence.period_start, "baseline").prefix
                keys += [key async for key in authority.redis.scan_iter(match=prefix + ":*")]
                run_prefix = RunCounter(fence.shard, "baseline").prefix
                keys += [key async for key in authority.redis.scan_iter(match=run_prefix + ":*")]
                if keys:
                    await authority.redis.delete(*keys)


async def enroll(sessions, authority, fence, context):
    attempt = await arm(context, ceiling=Decimal("1"))
    async with sessions() as session:
        digest = await enroll_funder_attempt_in_session(
            session, tenant_id=attempt.tenant_id, attempt_id=uuid.UUID(attempt.attempt_id), fence=fence
        )
        await session.commit()
    await authority.reserve(fence, uuid.UUID(attempt.attempt_id), digest, Decimal("1"))
    from framework.budget.user_redis import UserCounter, UserRedisCounter

    await UserRedisCounter(authority.redis).reserve(
        UserCounter(fence.shard, fence.period_start, "qa"),
        uuid.UUID(attempt.attempt_id),
        digest,
        Decimal("1"),
        Decimal("1000"),
        enforce=False,
    )
    return attempt


async def expire_operator_lease(sessions):
    # Fault-injection clock seam: only this random disposable schema is affected.
    async with sessions() as session:
        await session.execute(sa.text("UPDATE funder_authorities SET lease_until=now()-interval '1 second'"))
        await session.commit()


async def test_lost_reply_and_competing_delivery_workers_preserve_one_charge(monkeypatch):
    async with recovery_stack(monkeypatch) as (sessions, database, context, fence, authority):
        attempt = await enroll(sessions, authority, fence, context)
        await record(attempt)
        settle = authority.settle

        async def lost_reply(*args):
            assert database.pool.checkedout() == 0
            await settle(*args)
            raise AuthorityUnavailable("injected lost reply after Redis commit")

        monkeypatch.setattr(authority, "settle", lost_reply)
        assert await deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id) == 0
        assert (await authority.read(fence)).settled_usd == Decimal("0.25")
        monkeypatch.setattr(authority, "settle", settle)
        async with sessions() as session:
            await session.execute(sa.text("UPDATE funder_delivery_events SET next_retry_at=now()"))
            await session.commit()
        counts = await asyncio.gather(
            *(deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id) for _ in range(2))
        )
        assert sum(counts) == 1
        state = await authority.read(fence)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (Decimal("0.25"), 0, 0)


async def test_signed_corrections_remain_ordered_absolute_and_survive_rebuild(monkeypatch):
    from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
    from framework.billing.usage_adjustments import LlmUsageAdjustment, insert_llm_usage_adjustment_in_session
    from framework.budget.funder_rebuild import RebuildPending
    from framework.budget.funder_retirement import retire_funder_generation
    from tests.integration.test_durable_attempt_evidence import insert_llm_usage_event_in_session

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        attempt = await enroll(sessions, authority, fence, context)
        await record(attempt)
        async with sessions() as session:
            payload = await session.scalar(
                sa.text("SELECT payload FROM persistence_outbox WHERE handler='record_llm_usage'")
            )
            await insert_llm_usage_event_in_session(session, LlmUsageOutboxPayload.decode(payload))
            await session.commit()
            usage_id = await session.scalar(
                sa.text("SELECT id FROM llm_usage_events WHERE provider_attempt_id=:id"),
                {"id": uuid.UUID(attempt.attempt_id)},
            )
        for amount in ("-0.050000001", "0.100000001"):
            adjustment = LlmUsageAdjustment(
                uuid.uuid4().hex,
                str(usage_id),
                Decimal(amount),
                "qa",
                "captured correction",
                datetime.now(timezone.utc),
            )
            async with sessions() as session, session.begin():
                assert await insert_llm_usage_adjustment_in_session(session, adjustment)
        # Each batch claims only the next predecessor, even with limit=100.
        for expected in ("0.25", "0.20", "0.30"):
            assert await deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id) == 1
            assert (await authority.read(fence)).settled_usd == Decimal(expected)
        await expire_operator_lease(sessions)
        with pytest.raises(RebuildPending) as paused:
            await rebuild_funder(sessions, authority, fence, actor="qa", reason="checkpoint", max_pages=1)
        with pytest.raises(AuthorityUnavailable):
            await authority.read(fence)
        rebuilt = await rebuild_funder(
            sessions, authority, fence, actor="qa", reason="resume", resume_run_id=paused.value.run_id
        )
        assert (await authority.read(rebuilt)).settled_usd == Decimal("0.30")
        assert await deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id) == 0
        await expire_operator_lease(sessions)
        assert await retire_funder_generation(sessions, authority, rebuilt, run_id=paused.value.run_id)
        assert not await authority.redis.exists(fence.attempt_key(uuid.UUID(attempt.attempt_id)))
        assert (await authority.read(rebuilt)).settled_usd == Decimal("0.30")


async def test_99_stale_dispatches_retain_exposure_without_99_fake_charges(monkeypatch):
    from framework.budget import funder_delivery as delivery
    from framework.llm import litellm_service as llm

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        # Use the eligibility clock, not a zero-grace race between host and DB.
        async with sessions() as session:
            stale_at = await session.scalar(sa.text("SELECT now()-interval '10 minutes'"))
        arm_attempt = llm.arm_provider_dispatch_attempt

        async def arm_stale_attempt(**kwargs):
            return await arm_attempt(**{**kwargs, "now": stale_at})

        monkeypatch.setattr(llm, "arm_provider_dispatch_attempt", arm_stale_attempt)
        for _ in range(99):
            await enroll(sessions, authority, fence, context)
        assert await delivery.recover_funder_reservations(sessions, tenant_id="budget-disposable", limit=50) == 50
        assert await delivery.recover_funder_reservations(sessions, tenant_id="budget-disposable", limit=50) == 49
        assert await delivery.recover_funder_reservations(sessions, tenant_id="budget-disposable") == 0
        state = await authority.read(fence)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (0, 99, 99)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM llm_usage_events")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_delivery_events")) == 0
            assert (
                await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_evidence WHERE phase='unknown'"))
                == 99
            )


async def test_known_no_spend_transition_and_delivery_intent_roll_back_together(monkeypatch):
    from framework.billing.attempt_evidence import transition_attempt_in_session

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        attempt = await enroll(sessions, authority, fence, context)

        async def reject(session):
            await transition_attempt_in_session(
                session,
                attempt_id=attempt.attempt_id,
                tenant_id=attempt.tenant_id,
                usage_event_key=attempt.usage_event_key,
                phase="rejected",
                payload={"reason": "provider rejected before work"},
            )

        async with sessions() as session:
            await reject(session)
            await session.rollback()
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_delivery_events")) == 0
            assert await session.scalar(sa.text("SELECT phase FROM provider_attempt_evidence")) == "dispatchable"
            await reject(session)
            await session.commit()
        assert await deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id) == 1
        state = await authority.read(fence)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (0, 0, 0)
