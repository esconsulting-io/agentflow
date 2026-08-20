"""Real local proof for one-refill/one-retry budget admission."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from framework.budget.admission import BudgetAdmissionCoordinator, PostgresBudgetAdmissionStore
from framework.budget.context import BudgetContext, BudgetSubject
from framework.budget.enforcement import BudgetCounterFence, plan_budget_operation_in_session
from framework.budget.escrow import (
    BudgetRedisNamespace,
    RedisBudgetEscrow,
    RedisBudgetGrantApplier,
    RedisBudgetRecoveryFence,
    RedisBudgetRefillCoordinator,
)
from framework.budget.grant_repository import provision_budget_counters_in_session
from framework.budget.identity import (
    BudgetCounterSpec,
    BudgetPeriod,
    TenantShardIdentity,
    canonical_budget_subject_key,
    canonical_dimension_set_key,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_cold_admission_refills_once_then_durably_reserves() -> None:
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
        reservation_usd=Decimal("2"),
    )
    period = BudgetPeriod.from_instant(datetime.now(timezone.utc))
    expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
    namespace = BudgetRedisNamespace(
        shard=shard,
        period_start=period.period_start,
        primary_subject_key=subject_key,
        redis_epoch=1,
    )
    plan = None
    try:
        async with sessions() as session:
            active_redis_epoch = int(
                await session.scalar(
                    sa.text(
                        "UPDATE budget_redis_state SET state = 'active' WHERE singleton_id = 1 RETURNING redis_epoch"
                    )
                )
            )
            namespace = BudgetRedisNamespace(
                shard=shard,
                period_start=period.period_start,
                primary_subject_key=subject_key,
                redis_epoch=active_redis_epoch,
            )
            provisioned = await provision_budget_counters_in_session(
                session,
                period_start=period.period_start,
                budget_context=context,
                counter_specs=(spec,),
                policy_id="default",
                policy_version=1,
                policy_digest="d" * 64,
            )
            plan = await plan_budget_operation_in_session(
                session,
                event_key=f"test:{uuid.uuid4()}",
                period=period,
                shard=shard,
                budget_context=context,
                counter_fences=(
                    BudgetCounterFence(
                        spec=spec,
                        counter_generation=provisioned[0].counter_generation,
                        policy_fingerprint=provisioned[0].policy_fingerprint,
                        grant_sequence_watermark=0,
                    ),
                ),
                policy_id="default",
                policy_version=1,
                policy_digest="d" * 64,
                pricing_version="test-v1",
                redis_epoch=active_redis_epoch,
                expires_at=expires_at,
            )
            await session.commit()

        coordinator = BudgetAdmissionCoordinator(
            store=PostgresBudgetAdmissionStore(sessions, shard=shard),
            escrow=RedisBudgetEscrow(redis),
            grant_applier=RedisBudgetGrantApplier(redis),
            epoch_publisher=RedisBudgetRecoveryFence(redis),
            refill_coordinator=RedisBudgetRefillCoordinator(redis),
        )
        await coordinator.admit(
            plan=plan,
            namespace=namespace,
            refill_usd_by_counter={spec.counter_key: Decimal("10")},
            grant_expires_at=expires_at,
            reservation_ttl_seconds=600,
        )

        async with sessions() as session:
            operation = (
                await session.execute(
                    sa.text(
                        """
                        SELECT state FROM budget_operations
                        WHERE period_start = :period AND operation_id = :operation_id
                        """
                    ),
                    {"period": period.period_start, "operation_id": plan.operation_id},
                )
            ).one()
            balance = (
                await session.execute(
                    sa.text(
                        """
                        SELECT outstanding_granted_usd, unsettled_reserved_usd,
                               grant_sequence_watermark
                        FROM budget_monthly_balances balance
                        JOIN budget_operation_counters allocation
                          ON allocation.period_start = balance.period_start
                         AND allocation.counter_key = balance.counter_key
                        WHERE balance.period_start = :period
                          AND allocation.operation_id = :operation_id
                        """
                    ),
                    {"period": period.period_start, "operation_id": plan.operation_id},
                )
            ).one()
            # Redis capacity is reserved, while the journal stays planned until
            # the manager atomically acknowledges reservation and provider start.
            assert operation.state == "planned"
            # The refill is durable authority; ordinary reservation is only an
            # append event and is folded during a later refill/reconciliation.
            assert Decimal(balance.outstanding_granted_usd) == Decimal("10.00000000")
            assert Decimal(balance.unsettled_reserved_usd) == Decimal("0E-8")
            assert int(balance.grant_sequence_watermark) == 1
    finally:
        keys = [key async for key in redis.scan_iter(match=f"agentflow:budget:{namespace.hash_tag}:*")]
        if keys:
            await redis.delete(*keys)
        await redis.aclose()
        async with sessions() as session:
            if plan is not None:
                await session.execute(
                    sa.text("DELETE FROM budget_counter_events WHERE operation_id = :operation_id"),
                    {"operation_id": plan.operation_id},
                )
                await session.execute(
                    sa.text("DELETE FROM budget_operation_counters WHERE operation_id = :operation_id"),
                    {"operation_id": plan.operation_id},
                )
                await session.execute(
                    sa.text("DELETE FROM budget_operations WHERE operation_id = :operation_id"),
                    {"operation_id": plan.operation_id},
                )
            await session.execute(
                sa.text("DELETE FROM budget_capacity_grants WHERE counter_key = :counter_key"),
                {"counter_key": spec.counter_key},
            )
            await session.execute(
                sa.text("DELETE FROM budget_monthly_balances WHERE counter_key = :counter_key"),
                {"counter_key": spec.counter_key},
            )
            await session.execute(
                sa.text("DELETE FROM budget_subjects WHERE subject_key = :subject_key"),
                {"subject_key": subject_key},
            )
            await session.commit()
        await engine.dispose()
