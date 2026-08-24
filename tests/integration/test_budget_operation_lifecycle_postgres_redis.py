"""Local PostgreSQL + Redis proof of the provider-attempt budget lifecycle."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from framework.budget.context import BudgetContext, BudgetSubject
from framework.budget.enforcement import (
    BudgetCounterFence,
    BudgetOperationInvariantError,
    mark_budget_operation_proven_no_spend_in_session,
    mark_budget_operation_provider_rejected_no_spend_in_session,
    mark_budget_operation_provider_started_in_session,
    mark_budget_operation_recovery_required_in_session,
    mark_budget_operation_reserved_in_session,
    plan_budget_operation_in_session,
    settle_budget_operation_in_session,
)
from framework.budget.escrow import (
    BudgetRedisNamespace,
    PostgresCapacityGrant,
    RedisBudgetEscrow,
    RedisBudgetGrantApplier,
    RedisBudgetRecoveryFence,
)
from framework.budget.grant_repository import (
    begin_budget_redis_recovery_in_session,
    issue_capacity_grants_in_session,
    mark_capacity_grants_applied_in_session,
    provision_budget_counters_in_session,
)
from framework.budget.identity import (
    BudgetCounterSpec,
    BudgetPeriod,
    TenantShardIdentity,
    canonical_budget_subject_key,
    canonical_dimension_set_key,
)
from framework.budget.reconciliation import fold_budget_counter_events_in_session

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_provider_attempt_journals_before_call_without_hot_balance_updates() -> None:
    database_url = os.getenv("BUDGET_TEST_DATABASE_URL")
    redis_url = os.getenv("BUDGET_TEST_REDIS_URL")
    if not database_url or not redis_url:
        pytest.skip("BUDGET_TEST_DATABASE_URL and BUDGET_TEST_REDIS_URL are required")
    if database_url.startswith("postgresql://"):
        database_url = database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    aioredis = pytest.importorskip("redis.asyncio")
    redis = aioredis.from_url(redis_url, decode_responses=True)
    engine = create_async_engine(database_url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    tenant_database = f"budget_{uuid.uuid4().hex}"
    shard = TenantShardIdentity.from_tenant_database(
        environment="test",
        tenant_database=tenant_database,
    )
    subject = BudgetSubject(provider="default", subjectType="tenant", subjectId=tenant_database)
    context = BudgetContext(provider="default", primarySubject=subject)
    subject_key = canonical_budget_subject_key(context)
    spec = BudgetCounterSpec(
        subject_key=subject_key,
        counter_kind="primary",
        dimension_set_key=canonical_dimension_set_key({}),
        monthly_cap_usd=Decimal("10"),
        reservation_usd=Decimal("6"),
    )
    period = BudgetPeriod.from_instant(datetime.now(timezone.utc))
    expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
    namespace = None
    plan = None
    rejected_plan = None
    stale_plan = None
    try:
        async with sessions() as session:
            redis_epoch = await session.scalar(
                sa.text("UPDATE budget_redis_state SET state = 'active' WHERE singleton_id = 1 RETURNING redis_epoch")
            )
            assert redis_epoch is not None
            provisioned = await provision_budget_counters_in_session(
                session,
                period_start=period.period_start,
                budget_context=context,
                counter_specs=(spec,),
                policy_id="default",
                policy_version=1,
                policy_digest="d" * 64,
            )
            grants = await issue_capacity_grants_in_session(
                session,
                shard=shard,
                period_start=period.period_start,
                refill_id=uuid.uuid4(),
                requested_usd_by_counter={spec.counter_key: Decimal("10")},
                expires_at=expires_at,
            )
            await session.commit()

        namespace = BudgetRedisNamespace(
            shard=shard,
            period_start=period.period_start,
            primary_subject_key=subject_key,
            redis_epoch=int(redis_epoch),
        )
        await RedisBudgetRecoveryFence(redis).publish_epoch(namespace, expires_at=expires_at)
        grant = grants[0]
        assert await RedisBudgetGrantApplier(redis).apply(
            namespace=namespace,
            grant=PostgresCapacityGrant(
                grant_id=grant.grant_id,
                counter_key=grant.intent.counter_key,
                generation=grant.intent.counter_generation,
                grant_sequence=grant.intent.grant_sequence,
                policy_fingerprint=grant.intent.policy_fingerprint,
                amount_usd=grant.intent.capacity_usd,
                proof_digest=grant.intent.proof_digest,
                expires_at=grant.intent.expires_at,
            ),
        )
        async with sessions() as session:
            await mark_capacity_grants_applied_in_session(
                session,
                grants=((period.period_start, grant.grant_id),),
            )
            version_before = await session.scalar(
                sa.text(
                    """
                    SELECT version FROM budget_monthly_balances
                    WHERE period_start = :period_start AND counter_key = :counter_key
                    """
                ),
                {"period_start": period.period_start, "counter_key": spec.counter_key},
            )
            fence = BudgetCounterFence(
                spec=spec,
                counter_generation=provisioned[0].counter_generation,
                policy_fingerprint=provisioned[0].policy_fingerprint,
                grant_sequence_watermark=grant.intent.grant_sequence,
            )
            plan = await plan_budget_operation_in_session(
                session,
                event_key=f"test:{uuid.uuid4()}",
                period=period,
                shard=shard,
                budget_context=context,
                counter_fences=(fence,),
                policy_id="default",
                policy_version=1,
                policy_digest="d" * 64,
                pricing_version="test-v1",
                redis_epoch=int(redis_epoch),
                expires_at=expires_at,
            )
            await session.commit()

        escrow = RedisBudgetEscrow(redis)
        await escrow.reserve(
            namespace=namespace,
            operation_id=plan.operation_id,
            counters=plan.redis_counters,
            ttl_seconds=600,
        )
        async with sessions() as session:
            # The provider boundary atomically persists the reservation events
            # and provider-start timestamp from planned state.
            assert await mark_budget_operation_provider_started_in_session(session, plan=plan)
            with pytest.raises(BudgetOperationInvariantError):
                await mark_budget_operation_proven_no_spend_in_session(
                    session,
                    plan=plan,
                    redis_capacity_returned=True,
                )
            await session.commit()

        return_by_counter = {spec.counter_key: Decimal("2")}
        assert await escrow.reconcile(
            namespace=namespace,
            operation_id=plan.operation_id,
            counters=plan.redis_counters,
            return_usd_by_counter=return_by_counter,
            ttl_seconds=600,
        )
        async with sessions() as session:
            exact_actual = Decimal("3.9999999942")
            assert await settle_budget_operation_in_session(
                session,
                plan=plan,
                actual_cost_usd=exact_actual,
                redis_capacity_returned=True,
            )
            exact_rows = (
                await session.execute(
                    sa.text(
                        """
                        SELECT operation.actual_cost_usd AS operation_actual,
                               allocation.actual_cost_usd AS allocation_actual,
                               event.actual_cost_usd AS event_actual
                        FROM budget_operations operation
                        JOIN budget_operation_counters allocation
                          ON allocation.period_start = operation.period_start
                         AND allocation.operation_id = operation.operation_id
                        JOIN budget_counter_events event
                          ON event.period_start = allocation.period_start
                         AND event.operation_id = allocation.operation_id
                         AND event.counter_key = allocation.counter_key
                         AND event.event_kind = 'settled'
                        WHERE operation.period_start = :period_start
                          AND operation.operation_id = :operation_id
                        """
                    ),
                    {
                        "period_start": plan.period.period_start,
                        "operation_id": plan.operation_id,
                    },
                )
            ).one()
            assert Decimal(exact_rows.operation_actual) == exact_actual
            assert Decimal(exact_rows.allocation_actual) == exact_actual
            assert Decimal(exact_rows.event_actual) == exact_actual
            version_after_attempt = await session.scalar(
                sa.text(
                    """
                    SELECT version FROM budget_monthly_balances
                    WHERE period_start = :period_start AND counter_key = :counter_key
                    """
                ),
                {"period_start": period.period_start, "counter_key": spec.counter_key},
            )
            assert version_after_attempt == version_before
            await session.commit()

        async with sessions() as session:
            assert (
                await fold_budget_counter_events_in_session(
                    session,
                    period_start=period.period_start,
                    counter_keys=(spec.counter_key,),
                )
                == 2
            )
            assert (
                await fold_budget_counter_events_in_session(
                    session,
                    period_start=period.period_start,
                    counter_keys=(spec.counter_key,),
                )
                == 0
            )
            await session.commit()

        async with sessions() as session:
            folded_grants = await issue_capacity_grants_in_session(
                session,
                shard=shard,
                period_start=period.period_start,
                refill_id=uuid.uuid4(),
                requested_usd_by_counter={spec.counter_key: Decimal("1")},
                expires_at=expires_at,
            )
            assert folded_grants[0].intent.capacity_usd == Decimal("0E-8")
            row = (
                await session.execute(
                    sa.text(
                        """
                        SELECT committed_cost_usd, unsettled_reserved_usd,
                               outstanding_granted_usd, retained_recovery_usd,
                               settlement_watermark
                        FROM budget_monthly_balances
                        WHERE period_start = :period_start AND counter_key = :counter_key
                        """
                    ),
                    {"period_start": period.period_start, "counter_key": spec.counter_key},
                )
            ).one()
            assert Decimal(row.committed_cost_usd) == exact_actual
            assert Decimal(row.unsettled_reserved_usd) == Decimal("0E-8")
            assert Decimal(row.outstanding_granted_usd) == Decimal("6.00000000")
            assert Decimal(row.retained_recovery_usd) == Decimal("0E-8")
            assert int(row.settlement_watermark) > 0
            await session.commit()

        async with sessions() as session:
            rejected_plan = await plan_budget_operation_in_session(
                session,
                event_key=f"test:provider-rejected:{uuid.uuid4()}",
                period=period,
                shard=shard,
                budget_context=context,
                counter_fences=(fence,),
                policy_id="default",
                policy_version=1,
                policy_digest="d" * 64,
                pricing_version="test-v1",
                redis_epoch=int(redis_epoch),
                expires_at=expires_at,
            )
            await session.commit()
        await escrow.reserve(
            namespace=namespace,
            operation_id=rejected_plan.operation_id,
            counters=rejected_plan.redis_counters,
            ttl_seconds=600,
        )
        async with sessions() as session:
            assert await mark_budget_operation_provider_started_in_session(session, plan=rejected_plan)
            assert await mark_budget_operation_recovery_required_in_session(
                session,
                plan=rejected_plan,
            )
            await session.commit()
        assert await escrow.reconcile(
            namespace=namespace,
            operation_id=rejected_plan.operation_id,
            counters=rejected_plan.redis_counters,
            return_usd_by_counter={spec.counter_key: spec.reservation_usd},
            ttl_seconds=600,
        )
        async with sessions() as session:
            assert await mark_budget_operation_provider_rejected_no_spend_in_session(
                session,
                plan=rejected_plan,
                redis_capacity_returned=True,
            )
            await session.commit()
        async with sessions() as session:
            assert (
                await fold_budget_counter_events_in_session(
                    session,
                    period_start=period.period_start,
                    counter_keys=(spec.counter_key,),
                )
                == 2
            )
            rejected_state = await session.scalar(
                sa.text(
                    """
                    SELECT state FROM budget_operations
                    WHERE period_start = :period AND operation_id = :id
                    """
                ),
                {"period": period.period_start, "id": rejected_plan.operation_id},
            )
            rejected_balance = (
                await session.execute(
                    sa.text(
                        """
                        SELECT committed_cost_usd, unsettled_reserved_usd,
                               outstanding_granted_usd
                        FROM budget_monthly_balances
                        WHERE period_start = :period_start AND counter_key = :counter_key
                        """
                    ),
                    {"period_start": period.period_start, "counter_key": spec.counter_key},
                )
            ).one()
            assert rejected_state == "proven_no_spend"
            assert Decimal(rejected_balance.committed_cost_usd) == exact_actual
            assert Decimal(rejected_balance.unsettled_reserved_usd) == Decimal("0E-8")
            assert Decimal(rejected_balance.outstanding_granted_usd) == Decimal("6.00000000")
            await session.commit()

        async with sessions() as session:
            stale_plan = await plan_budget_operation_in_session(
                session,
                event_key=f"test:stale:{uuid.uuid4()}",
                period=period,
                shard=shard,
                budget_context=context,
                counter_fences=(fence,),
                policy_id="default",
                policy_version=1,
                policy_digest="d" * 64,
                pricing_version="test-v1",
                redis_epoch=plan.redis_epoch,
                expires_at=expires_at,
            )
            await session.commit()
        await escrow.reserve(
            namespace=namespace,
            operation_id=stale_plan.operation_id,
            counters=stale_plan.redis_counters,
            ttl_seconds=600,
        )
        async with sessions() as session:
            await begin_budget_redis_recovery_in_session(session)
            await session.commit()
        async with sessions() as session:
            with pytest.raises(BudgetOperationInvariantError, match="could not enter reserved"):
                await mark_budget_operation_reserved_in_session(session, plan=stale_plan)
            stale_event_count = await session.scalar(
                sa.text(
                    """
                    SELECT count(*) FROM budget_counter_events
                    WHERE period_start = :period AND operation_id = :id
                    """
                ),
                {"period": period.period_start, "id": stale_plan.operation_id},
            )
            assert stale_event_count == 0
    finally:
        keys = (
            [key async for key in redis.scan_iter(match=f"agentflow:budget:{namespace.hash_tag}:*")]
            if namespace is not None
            else []
        )
        if keys:
            await redis.delete(*keys)
        await redis.aclose()
        async with sessions() as session:
            for cleanup_plan in (plan, rejected_plan, stale_plan):
                if cleanup_plan is None:
                    continue
                await session.execute(
                    sa.text("DELETE FROM budget_counter_events WHERE period_start = :period AND operation_id = :id"),
                    {"period": period.period_start, "id": cleanup_plan.operation_id},
                )
                await session.execute(
                    sa.text(
                        "DELETE FROM budget_operation_counters WHERE period_start = :period AND operation_id = :id"
                    ),
                    {"period": period.period_start, "id": cleanup_plan.operation_id},
                )
                await session.execute(
                    sa.text("DELETE FROM budget_operations WHERE period_start = :period AND operation_id = :id"),
                    {"period": period.period_start, "id": cleanup_plan.operation_id},
                )
            await session.execute(
                sa.text("DELETE FROM budget_capacity_grants WHERE period_start = :period AND counter_key = :key"),
                {"period": period.period_start, "key": spec.counter_key},
            )
            await session.execute(
                sa.text("DELETE FROM budget_monthly_balances WHERE period_start = :period AND counter_key = :key"),
                {"period": period.period_start, "key": spec.counter_key},
            )
            await session.execute(
                sa.text("DELETE FROM budget_subjects WHERE subject_key = :key"),
                {"key": subject_key},
            )
            await session.execute(sa.text("UPDATE budget_redis_state SET state = 'recovering' WHERE singleton_id = 1"))
            await session.commit()
        await engine.dispose()


async def test_expired_reservation_is_released_unless_the_attempt_reached_a_provider() -> None:
    """A reservation left by a dead attempt comes back; an uncertain one does not.

    A reservation is charged the moment it is taken and returned only by a
    settle or a release, so an attempt that dies in between holds it for the
    rest of the period - a deploy or a lost process is enough. Releasing on
    expiry closes that.

    An attempt that reached a provider is different: it may have billed, and its
    reservation is what keeps the cap honest until the outcome is known. Those
    stay held, which is why the guard is provider_started_at and not expiry
    alone.
    """

    from framework.budget.enforcement import release_expired_budget_operations_in_session

    database_url = os.getenv("BUDGET_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("BUDGET_TEST_DATABASE_URL is required")
    if database_url.startswith("postgresql://"):
        database_url = database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    engine = create_async_engine(database_url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    tenant_database = f"expiry_{uuid.uuid4().hex}"
    shard = TenantShardIdentity.from_tenant_database(environment="test", tenant_database=tenant_database)
    subject = BudgetSubject(provider="default", subjectType="tenant", subjectId=tenant_database)
    context = BudgetContext(provider="default", primarySubject=subject)
    subject_key = canonical_budget_subject_key(context)
    spec = BudgetCounterSpec(
        subject_key=subject_key,
        counter_kind="primary",
        dimension_set_key=canonical_dimension_set_key({}),
        monthly_cap_usd=Decimal("10"),
        reservation_usd=Decimal("0.05"),
        dimensions=(),
    )
    period = BudgetPeriod.from_instant(datetime.now(timezone.utc))
    expired_at = datetime.now(timezone.utc) - timedelta(hours=1)
    try:
        async with sessions() as session:
            redis_epoch = await session.scalar(
                sa.text("UPDATE budget_redis_state SET state = 'active' WHERE singleton_id = 1 RETURNING redis_epoch")
            )
            provisioned = await provision_budget_counters_in_session(
                session,
                period_start=period.period_start,
                budget_context=context,
                counter_specs=(spec,),
                policy_id="expiry-sweep-test",
                policy_version=1,
                policy_digest="e" * 64,
            )
            fence = BudgetCounterFence(
                spec=spec,
                counter_generation=provisioned[0].counter_generation,
                policy_fingerprint=provisioned[0].policy_fingerprint,
                grant_sequence_watermark=0,
            )
            plans = []
            for _ in range(2):
                plans.append(
                    await plan_budget_operation_in_session(
                        session,
                        event_key=f"test:expiry:{uuid.uuid4()}",
                        period=period,
                        shard=shard,
                        budget_context=context,
                        counter_fences=(fence,),
                        policy_id="expiry-sweep-test",
                        policy_version=1,
                        policy_digest="e" * 64,
                        pricing_version="test-v1",
                        redis_epoch=int(redis_epoch),
                        expires_at=expired_at,
                    )
                )
            for plan in plans:
                await mark_budget_operation_reserved_in_session(session, plan=plan)
            # One attempt reached a provider: its outcome is unknown, so its
            # reservation must survive the sweep.
            await session.execute(
                sa.text(
                    """
                    UPDATE budget_operations SET provider_started_at = now()
                    WHERE period_start = :period_start AND operation_id = :operation_id
                    """
                ),
                {"period_start": period.period_start, "operation_id": plans[1].operation_id},
            )
            await session.commit()

        async with sessions() as session:
            await release_expired_budget_operations_in_session(session, limit=50)
            await session.commit()

        async with sessions() as session:
            states = {
                row["operation_id"]: row["state"]
                for row in (
                    await session.execute(
                        sa.text("SELECT operation_id, state FROM budget_operations WHERE operation_id = ANY(:ids)"),
                        {"ids": [plan.operation_id for plan in plans]},
                    )
                ).mappings()
            }
        assert states[plans[0].operation_id] == "proven_no_spend"
        assert states[plans[1].operation_id] == "reserved"
    finally:
        await engine.dispose()
