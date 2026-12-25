"""Recovery contracts on disposable PostgreSQL and real Redis; no provider calls."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
import os
import uuid

import pytest
import sqlalchemy as sa

from agentflow_core.budget import provider_dispatch_attempt
from agentflow_core.budget.funder_authority import AuthorityUnavailable, FunderFence, FunderRedisAuthority
from agentflow_core.budget.funder_delivery import deliver_funder_events, enroll_funder_attempt_in_session
from agentflow_core.budget.funder_enrollment import enroll_funder
from agentflow_core.budget.funder_rebuild import rebuild_funder
from agentflow_core.budget.identity import TenantShardIdentity, canonical_budget_subject_key_for
from tests.fixtures.funder_redis_scripts import around_redis_scripts
from tests.integration.test_durable_attempt_evidence import (
    arm,
    isolated_attempts,
    mark_historical_dispatch,
    record,
    scope,
    upgrade_opening_ledger,
)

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


async def test_bounded_recovery_renews_its_live_owner_without_multiplying_generations(monkeypatch):
    from agentflow_core.budget import funder_rebuild as rebuild

    monkeypatch.setattr(rebuild, "PAGE_SIZE", 1)
    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        await record(await enroll(sessions, authority, fence, context))
        await enroll(sessions, authority, fence, context)
        await expire_operator_lease(sessions)
        with pytest.raises(rebuild.RebuildPending) as pending:
            await rebuild.rebuild_funder(sessions, authority, fence, actor="qa", reason="bounded", max_pages=1)
        run_id = pending.value.run_id
        guard = fence.prefix + ":recovery"
        for page in range(2):
            # Advance this owned lease near its deadline without a wall-clock sleep.
            async with sessions() as session:
                deadline = await session.scalar(
                    sa.text(
                        "UPDATE funder_authorities SET lease_until=clock_timestamp()+interval '30 seconds' "
                        "RETURNING lease_until"
                    )
                )
                await session.commit()
            await authority.redis.hset(guard, "until", str(int(deadline.timestamp()) - 5))
            if page == 0:
                with pytest.raises(rebuild.RebuildPending) as resumed:
                    await rebuild.rebuild_funder(
                        sessions, authority, fence, actor="qa", reason="bounded", resume_run_id=run_id, max_pages=1
                    )
                assert resumed.value.run_id == run_id
            else:
                target = await rebuild.rebuild_funder(
                    sessions, authority, fence, actor="qa", reason="bounded", resume_run_id=run_id, max_pages=1
                )
            async with sessions() as session:
                renewed = await session.scalar(sa.text("SELECT lease_until FROM funder_authorities"))
            assert (renewed - deadline).total_seconds() > 500
            assert int(await authority.redis.hget(guard, "until")) == int(renewed.timestamp()) - 5
            if page == 0:
                owner = await authority.redis.hgetall(guard)
                assert (
                    await authority.redis.eval(
                        rebuild._BEGIN,
                        3,
                        guard,
                        fence.state_key,
                        fence.prefix + ":generation:" + owner["generation"] + ":build",
                        owner["epoch"],
                        owner["token"],
                        owner["generation"],
                        int(owner["until"]) - 5,
                        "ignored-replayed-checksum",
                        0,
                        0,
                        0,
                    )
                    == "existing"
                )
                assert await authority.redis.hgetall(guard) == owner
        state = await authority.read(target)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (Decimal("0.25"), 1, 1)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_rebuild_runs")) == 2
        # A completed resume may finish a lost OPEN, but cannot prolong ownership.
        await rebuild.rebuild_funder(sessions, authority, target, actor="qa", reason="lost open", resume_run_id=run_id)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT lease_until FROM funder_authorities")) == renewed


@pytest.mark.parametrize(
    "ownership_change",
    ["lease_until=clock_timestamp()-interval '1 second'", "epoch=epoch+1", "opening_revision=opening_revision+1"],
)
async def test_resume_cannot_renew_expired_or_superseded_ownership(monkeypatch, ownership_change):
    from agentflow_core.budget import funder_rebuild as rebuild

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        await enroll(sessions, authority, fence, context)
        await expire_operator_lease(sessions)
        with pytest.raises(rebuild.RebuildPending) as pending:
            await rebuild.rebuild_funder(sessions, authority, fence, actor="qa", reason="bounded", max_pages=1)
        async with sessions() as session:
            before = (
                (await session.execute(sa.text(f"UPDATE funder_authorities SET {ownership_change} RETURNING *")))
                .mappings()
                .one()
            )
            await session.commit()
        guard = await authority.redis.hgetall(fence.prefix + ":recovery")
        with pytest.raises(AuthorityUnavailable, match="current unexpired rebuild lease"):
            await rebuild.rebuild_funder(
                sessions, authority, fence, actor="qa", reason="stale resume", resume_run_id=pending.value.run_id
            )
        async with sessions() as session:
            assert (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one() == before
        assert await authority.redis.hgetall(fence.prefix + ":recovery") == guard


async def test_worker_retires_abandoned_generations_only_after_audited_replacement(monkeypatch):
    from agentflow_core.budget import funder_rebuild as rebuild
    from agentflow_core.budget.funder_retirement import retire_due_funder_generations

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        attempt = await enroll(sessions, authority, fence, context)
        await record(attempt)
        await enroll(sessions, authority, fence, context)
        await expire_operator_lease(sessions)
        with pytest.raises(rebuild.RebuildPending):
            await rebuild.rebuild_funder(sessions, authority, fence, actor="qa", reason="abandoned", max_pages=1)
        assert await retire_due_funder_generations(sessions, authority, limit=1) == "idle"
        await expire_operator_lease(sessions)
        target = await rebuild.rebuild_funder(sessions, authority, fence, actor="qa", reason="replacement")
        assert await retire_due_funder_generations(sessions, authority, limit=1) == "idle"
        await expire_operator_lease(sessions)
        pattern = fence.prefix + ":generation:*"
        before = {key async for key in authority.redis.scan_iter(match=pattern)}
        async with sessions() as session:
            await session.execute(sa.text("UPDATE funder_authorities SET opening_revision=opening_revision+1"))
            await session.commit()
        assert await retire_due_funder_generations(sessions, authority, limit=1) == "idle"
        assert {key async for key in authority.redis.scan_iter(match=pattern)} == before
        async with sessions() as session:
            await session.execute(sa.text("UPDATE funder_authorities SET opening_revision=opening_revision-1"))
            await session.commit()
        for _ in range(12):
            outcome = await retire_due_funder_generations(sessions, authority, limit=1)
            after = {key async for key in authority.redis.scan_iter(match=pattern)}
            # One binding, one correction and at most one build key per page.
            assert len(before - after) <= 3
            assert before >= after
            before = after
            if outcome == "idle":
                break
        else:
            pytest.fail("Obsolete receipt retirement did not finish its bounded pages")
        assert len(after) == 3  # Two current receipts and their current build checkpoint.
        assert all(f":generation:{target.generation}:" in key for key in after)
        state = await authority.read(target)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (Decimal("0.25"), 1, 1)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_evidence")) == 2
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_delivery_events")) == 1
            assert (
                await session.scalar(sa.text("SELECT delivered_generation FROM funder_delivery_events"))
                == target.generation
            )


async def test_full_cache_recovers_at_fixed_capacity_and_repeated_rebuilds_plateau(monkeypatch):
    from redis.exceptions import OutOfMemoryError

    from agentflow_core.budget import funder_retirement as retirement
    from agentflow_core.budget.funder_delivery import fence_from_row
    from agentflow_core.budget.funder_rebuild import RebuildPending
    from agentflow_core.budget.funder_reconciliation import RECONCILIATION_ACTOR, reconcile_due_funders
    from agentflow_core.workers import funder_recovery_worker as worker

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        await record(await enroll(sessions, authority, fence, context))
        await enroll(sessions, authority, fence, context)
        # Enough obsolete receipts to reclaim both dataset space and the fixed
        # command/script overhead of a fresh worker; the limit never increases.
        abandoned_generations = 256
        for _ in range(abandoned_generations):
            await expire_operator_lease(sessions)
            with pytest.raises(RebuildPending):
                await rebuild_funder(
                    sessions, authority, fence, actor=RECONCILIATION_ACTOR, reason="interrupted", max_pages=1
                )
        await expire_operator_lease(sessions)
        redis = authority.redis
        guard = fence.prefix + ":recovery"
        await redis.hset(guard, "until", str(int((await redis.time())[0]) - 1))
        original_limit = (await redis.config_get("maxmemory"))["maxmemory"]
        memory = await redis.info("memory")
        fixed_limit = memory["used_memory"] - memory["mem_not_counted_for_evict"] - 65536
        await redis.config_set("maxmemory", fixed_limit)
        try:
            with pytest.raises(OutOfMemoryError):
                await redis.set("retention-probe", "must-not-fit")
            # A newly started worker must be able to connect even while writes fail.
            async with FunderRedisAuthority.connect(os.environ["BUDGET_TEST_REDIS_URL"], max_connections=2):
                pass
            # Production kept advancing durable owners after Redis BEGIN writes
            # failed. The retained Redis closure can belong to an older epoch.
            for _ in range(2):
                await expire_operator_lease(sessions)
                with pytest.raises(OutOfMemoryError):
                    await rebuild_funder(
                        sessions, authority, fence, actor=RECONCILIATION_ACTOR, reason="OOM before Redis BEGIN"
                    )
            async with sessions() as session:
                deadline = await session.scalar(
                    sa.text(
                        "UPDATE funder_authorities SET lease_until=clock_timestamp()+interval '30 seconds' "
                        "RETURNING lease_until"
                    )
                )
                run_id = await session.scalar(sa.text("SELECT lease_token FROM funder_authorities"))
                await session.commit()
            with pytest.raises(OutOfMemoryError):
                await rebuild_funder(
                    sessions,
                    authority,
                    fence,
                    actor=RECONCILIATION_ACTOR,
                    reason="OOM resume must not renew",
                    resume_run_id=run_id,
                )
            async with sessions() as session:
                assert await session.scalar(sa.text("SELECT lease_until FROM funder_authorities")) == deadline
            await expire_operator_lease(sessions)
            monkeypatch.setattr(retirement, "RECLAIM_MAX_PAGES", 1, raising=False)
            monkeypatch.setattr(worker, "get_async_session", sessions)
            before = {key async for key in redis.scan_iter(match=fence.prefix + ":generation:*")}
            token = worker._authority.set(authority)
            try:
                result = await worker.handle_funder_hourly_reconciliation("budget-disposable", {})
            finally:
                worker._authority.reset(token)
            assert result == {"generation_retirement": "reclaiming"}
            after = {key async for key in redis.scan_iter(match=fence.prefix + ":generation:*")}
            assert len(before - after) <= 201
            # Reclamation does not allocate another reconstruction or acknowledge evidence.
            async with sessions() as session:
                assert (
                    await session.scalar(sa.text("SELECT count(*) FROM funder_rebuild_runs"))
                    == abandoned_generations + 3
                )
                assert await session.scalar(sa.text("SELECT delivered_generation FROM funder_delivery_events")) is None
            for _ in range(abandoned_generations + 3):
                if await retirement.retire_due_funder_generations(sessions, authority) != "reclaiming":
                    break
            else:
                pytest.fail("Closed obsolete generations did not drain")
            assert await reconcile_due_funders(sessions, authority) == {"checkpointed": 1}
            assert await reconcile_due_funders(sessions, authority) == {"recovered": 1}
            # Several further recoveries must finish and return to one retained generation.
            for _ in range(3):
                async with sessions() as session:
                    row = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
                current = fence_from_row(row)
                assert (await authority.read(current)).reserved_usd == 1
                await expire_operator_lease(sessions)
                await retirement.retire_due_funder_generations(sessions, authority)
                keys = [key async for key in redis.scan_iter(match=fence.prefix + ":generation:*")]
                assert len(keys) == 3
                assert (await redis.config_get("maxmemory"))["maxmemory"] == str(fixed_limit)
                target = await rebuild_funder(sessions, authority, current, actor="qa", reason="repeat recovery")
                state = await authority.read(target)
                assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (Decimal("0.25"), 1, 1)
            await expire_operator_lease(sessions)
            await retirement.retire_due_funder_generations(sessions, authority)
            assert len([key async for key in redis.scan_iter(match=fence.prefix + ":generation:*")]) == 3
        finally:
            await redis.config_set("maxmemory", original_limit)
            await redis.delete("retention-probe")


@pytest.mark.parametrize("closure", ["lost", "wrong-token", "unknown-run", "wrong-generation", "unexpired"])
async def test_closed_reclamation_requires_absent_or_matching_expired_redis_state(monkeypatch, closure):
    from agentflow_core.budget.funder_delivery import fence_from_row
    from agentflow_core.budget.funder_rebuild import RebuildPending
    from agentflow_core.budget.funder_reconciliation import RECONCILIATION_ACTOR, reconcile_due_funders
    from agentflow_core.budget.funder_retirement import retire_due_funder_generations

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        await record(await enroll(sessions, authority, fence, context))
        await enroll(sessions, authority, fence, context)
        await expire_operator_lease(sessions)
        with pytest.raises(RebuildPending):
            await rebuild_funder(
                sessions, authority, fence, actor=RECONCILIATION_ACTOR, reason="interrupted", max_pages=1
            )
        await expire_operator_lease(sessions)
        redis = authority.redis
        guard = fence.prefix + ":recovery"
        if closure == "lost":
            await redis.delete(guard, fence.state_key)
            assert await retire_due_funder_generations(sessions, authority) == "completed"
            assert await reconcile_due_funders(sessions, authority) == {"checkpointed": 1}
            assert await reconcile_due_funders(sessions, authority) == {"recovered": 1}
            async with sessions() as session:
                row = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
            state = await authority.read(fence_from_row(row))
            assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (Decimal("0.25"), 1, 1)
        else:
            if closure == "wrong-token":
                await redis.hset(guard, mapping={"token": str(uuid.uuid4()), "until": "1"})
            elif closure == "unknown-run":
                token = str(uuid.uuid4())
                await redis.hset(guard, mapping={"token": token, "until": "1"})
                await redis.hset(fence.state_key, "blocked", token)
            elif closure == "wrong-generation":
                await redis.hset(guard, mapping={"generation": str(uuid.uuid4()), "until": "1"})
            before = {key async for key in redis.scan_iter(match=fence.prefix + ":generation:*")}
            with pytest.raises(AuthorityUnavailable, match="matching expired Redis closure"):
                await retire_due_funder_generations(sessions, authority)
            assert {key async for key in redis.scan_iter(match=fence.prefix + ":generation:*")} == before
            async with sessions() as session:
                assert await session.scalar(sa.text("SELECT delivered_generation FROM funder_delivery_events")) is None


async def test_outcome_committing_after_rebuild_cutoff_delivers_to_new_generation(monkeypatch):
    from agentflow_core.budget import funder_rebuild as rebuild

    async with recovery_stack(monkeypatch) as (sessions, database, context, fence, authority):
        attempt = await enroll(sessions, authority, fence, context)
        await expire_operator_lease(sessions)

        async def commit_after_cutoff(script, _keys, _args, run):
            assert database.pool.checkedout() == 0
            if script == rebuild._BEGIN:
                await record(attempt)
            return await run()

        around_redis_scripts(monkeypatch, authority, commit_after_cutoff)
        target = await rebuild_funder(sessions, authority, fence, actor="qa", reason="concurrent outcome")
        state = await authority.read(target)
        assert (state.settled_usd, state.reserved_usd) == (0, 1)
        assert await deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id) == 1
        state = await authority.read(target)
        assert (state.settled_usd, state.reserved_usd) == (Decimal("0.25"), 0)


async def test_lost_rebuild_page_reply_replays_without_duplication(monkeypatch):
    from agentflow_core.budget import funder_rebuild as rebuild

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        attempt = await enroll(sessions, authority, fence, context)
        await record(attempt)
        await expire_operator_lease(sessions)

        async def lost_page_reply(script, _keys, _args, run):
            reply = await run()
            if script == rebuild._PAGE:
                raise AuthorityUnavailable("lost page reply")
            return reply

        restore_redis_scripts = around_redis_scripts(monkeypatch, authority, lost_page_reply)
        with pytest.raises(AuthorityUnavailable, match="lost page"):
            await rebuild_funder(sessions, authority, fence, actor="qa", reason="page reply loss")
        async with sessions() as session:
            run_id = await session.scalar(sa.text("SELECT run_id FROM funder_rebuild_runs ORDER BY epoch DESC LIMIT 1"))
        restore_redis_scripts()
        target = await rebuild_funder(sessions, authority, fence, actor="qa", reason="resume", resume_run_id=run_id)
        state = await authority.read(target)
        assert (state.settled_usd, state.reserved_usd) == (Decimal("0.25"), 0)


async def test_recovery_rejects_wrong_tenant_before_io(monkeypatch):
    from agentflow_core.budget.funder_delivery import recover_funder_reservations

    async with recovery_stack(monkeypatch) as (sessions, _, _, _, authority):
        with pytest.raises(ValueError, match="active tenant"):
            await deliver_funder_events(sessions, authority, tenant_id="different-tenant")
        with pytest.raises(ValueError, match="active tenant"):
            await recover_funder_reservations(sessions, tenant_id="different-tenant")


async def test_unprivileged_session_cannot_rebuild(monkeypatch):
    from agentflow_core.budget.recovery_role import require_recovery_role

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
    from agentflow_core.budget.funder_rebuild import _BEGIN, _run_script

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
    async with recovery_stack(monkeypatch) as (sessions, database, context, fence, authority):
        attempts = [await enroll(sessions, authority, fence, context) for _ in range(2)]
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
            await session.execute(sa.text("UPDATE funder_authorities SET lease_until=now()-interval '1 second'"))
            await session.commit()
        rebuilt = await rebuild_funder(sessions, authority, fence, actor="qa", reason="lost state")
        with pytest.raises(AuthorityUnavailable):
            await authority.read(fence)
        state = await authority.read(rebuilt)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (Decimal("0.25"), 1, 1)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_evidence")) == 2


@asynccontextmanager
async def recovery_stack(
    monkeypatch, *, user_cap=None, opening_amounts=(), period_start=None, retirement_certificates=True
):
    monkeypatch.setattr("agentflow_core.config.settings.settings.ENVIRONMENT", "test")
    async with isolated_attempts(monkeypatch, pool_size=2, retirement_certificates=retirement_certificates) as (
        sessions,
        database,
    ):
        from agentflow_core.budget.policy import BudgetPolicyDocument
        from agentflow_core.budget.policy_store import ensure_budget_policy_in_session
        from agentflow_core.database.migration_models import BudgetPolicyActive, BudgetPolicyVersion, UserBudgetConfig

        async with database.begin() as connection:
            for table in (BudgetPolicyVersion.__table__, BudgetPolicyActive.__table__, UserBudgetConfig.__table__):
                await connection.run_sync(lambda sync, table=table: table.create(sync))
        async with sessions() as session:
            active_policy = await ensure_budget_policy_in_session(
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
            period_start if period_start is not None else datetime.now(timezone.utc).date().replace(day=1),
            uuid.uuid4(),
            active_policy.digest,
            active_policy.document.monthly_cap_usd,
        )
        from tests.integration.test_funder_enrollment import historical_event

        for amount, user_id in opening_amounts:
            await historical_event(sessions, fence, amount, user_id=user_id)
        async with database.begin() as connection:
            await connection.run_sync(upgrade_opening_ledger)
        async with FunderRedisAuthority.connect(os.environ["BUDGET_TEST_REDIS_URL"], max_connections=2) as authority:
            try:
                fence = await enroll_funder(
                    sessions, authority, fence, context=context, actor="qa", reason="disposable fixture"
                )
                from agentflow_core.budget.user_reconciliation import reconcile_runs, reconcile_users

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
                from agentflow_core.budget.run_budget import RunCounter
                from agentflow_core.budget.user_redis import UserCounter

                prefix = UserCounter(fence.shard, fence.period_start, "baseline").prefix
                keys += [key async for key in authority.redis.scan_iter(match=prefix + ":*")]
                run_prefix = RunCounter(fence.shard, "baseline").prefix
                keys += [key async for key in authority.redis.scan_iter(match=run_prefix + ":*")]
                if keys:
                    await authority.redis.delete(*keys)


async def enroll(sessions, authority, fence, context):
    attempt = await arm(context, ceiling=Decimal("1"), dispatchable=False)
    async with sessions() as session:
        digest = await enroll_funder_attempt_in_session(
            session, tenant_id=attempt.tenant_id, attempt_id=uuid.UUID(attempt.attempt_id), fence=fence
        )
        await session.commit()
    await authority.reserve(fence, uuid.UUID(attempt.attempt_id), digest, Decimal("1"))
    from agentflow_core.budget.user_redis import UserCounter, UserRedisCounter

    await UserRedisCounter(authority.redis).reserve(
        UserCounter(fence.shard, fence.period_start, "qa"),
        uuid.UUID(attempt.attempt_id),
        digest,
        Decimal("1"),
        Decimal("1000"),
        enforce=False,
    )
    await mark_historical_dispatch(attempt)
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
    from tests.integration.test_durable_attempt_evidence import defer_usage_projection

    defer_usage_projection(monkeypatch)
    from agentflow_core.billing.usage_adjustments import LlmUsageAdjustment, insert_llm_usage_adjustment_in_session
    from agentflow_core.budget.funder_rebuild import RebuildPending
    from agentflow_core.budget.funder_retirement import retire_funder_generation
    from agentflow_core.usage_contracts.llm_usage_outbox import LlmUsageOutboxPayload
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
    from agentflow_core.budget import funder_delivery as delivery

    async with recovery_stack(monkeypatch) as (sessions, _, context, fence, authority):
        # Use the eligibility clock, not a zero-grace race between host and DB.
        async with sessions() as session:
            stale_at = await session.scalar(sa.text("SELECT now()-interval '10 minutes'"))
        arm_attempt = provider_dispatch_attempt.arm_provider_dispatch_attempt

        async def arm_stale_attempt(**kwargs):
            return await arm_attempt(**{**kwargs, "now": stale_at})

        monkeypatch.setattr(provider_dispatch_attempt, "arm_provider_dispatch_attempt", arm_stale_attempt)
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
    from agentflow_core.budget.attempt_evidence import transition_attempt_in_session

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
