"""Real-Redis correctness proof for bounded multi-counter budget admission."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import os
import uuid

import pytest

from framework.budget.escrow import (
    BudgetRedisCapacityDenied,
    BudgetRedisNamespace,
    PostgresCapacityGrant,
    RedisBudgetEscrow,
    RedisBudgetGrantApplier,
    RedisBudgetRecoveryFence,
    RedisCounterReservation,
    create_budget_redis_client,
)
from framework.budget.identity import TenantShardIdentity

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _counter(key_character: str, amount: str) -> RedisCounterReservation:
    return RedisCounterReservation(
        counter_key=key_character * 64,
        generation=1,
        policy_fingerprint="f" * 64,
        amount_usd=Decimal(amount),
    )


async def test_real_redis_reserves_all_counters_or_none_under_concurrency() -> None:
    redis_url = os.getenv("BUDGET_TEST_REDIS_URL")
    if not redis_url:
        pytest.skip("BUDGET_TEST_REDIS_URL is required for the real Redis budget test")
    pytest.importorskip("redis.asyncio")
    redis = create_budget_redis_client(
        redis_url,
        max_connections=64,
        pool_wait_seconds=2,
        socket_timeout_seconds=2,
    )
    namespace = BudgetRedisNamespace(
        shard=TenantShardIdentity.from_tenant_database(
            environment="test",
            tenant_database=f"budget_{uuid.uuid4().hex}",
        ),
        period_start=date(2026, 8, 1),
        primary_subject_key="a" * 64,
        redis_epoch=1,
    )
    expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
    counters = (_counter("b", "6"), _counter("c", "6"))
    ordered = tuple(sorted(counters, key=lambda counter: counter.counter_key))
    try:
        await RedisBudgetRecoveryFence(redis).publish_epoch(namespace, expires_at=expires_at)
        applier = RedisBudgetGrantApplier(redis)
        for counter in ordered:
            grant = PostgresCapacityGrant(
                grant_id=uuid.uuid4(),
                counter_key=counter.counter_key,
                generation=counter.generation,
                grant_sequence=1,
                policy_fingerprint=counter.policy_fingerprint,
                amount_usd=Decimal("10"),
                proof_digest=uuid.uuid4().hex + uuid.uuid4().hex,
                expires_at=expires_at,
            )
            assert await applier.apply(namespace=namespace, grant=grant)
            assert not await applier.apply(namespace=namespace, grant=grant)

        escrow = RedisBudgetEscrow(redis)
        operation_ids = (uuid.uuid4(), uuid.uuid4())

        async def reserve(operation_id: uuid.UUID) -> bool:
            try:
                await escrow.reserve(
                    namespace=namespace,
                    operation_id=operation_id,
                    counters=counters,
                    ttl_seconds=600,
                )
            except BudgetRedisCapacityDenied:
                return False
            return True

        outcomes = await asyncio.gather(*(reserve(operation_id) for operation_id in operation_ids))
        assert sorted(outcomes) == [False, True]

        capacity_keys = [
            f"{namespace.prefix}:generation:{counter.generation}:counter:{counter.counter_key}" for counter in ordered
        ]
        assert await redis.mget(capacity_keys) == ["400000000", "400000000"]

        winning_operation = operation_ids[outcomes.index(True)]
        returns = {counter.counter_key: Decimal("2") for counter in ordered}
        assert await escrow.reconcile(
            namespace=namespace,
            operation_id=winning_operation,
            counters=counters,
            return_usd_by_counter=returns,
            ttl_seconds=600,
        )
        assert not await escrow.reconcile(
            namespace=namespace,
            operation_id=winning_operation,
            counters=counters,
            return_usd_by_counter=returns,
            ttl_seconds=600,
        )
        assert await redis.mget(capacity_keys) == ["600000000", "600000000"]
    finally:
        keys = [key async for key in redis.scan_iter(match=f"agentflow:budget:{namespace.hash_tag}:*")]
        if keys:
            await redis.delete(*keys)
        await redis.aclose()


async def test_real_redis_hard_stops_five_hundred_concurrent_hot_subject_attempts() -> None:
    redis_url = os.getenv("BUDGET_TEST_REDIS_URL")
    if not redis_url:
        pytest.skip("BUDGET_TEST_REDIS_URL is required for the real Redis budget test")
    pytest.importorskip("redis.asyncio")
    pool_size = 64
    redis = create_budget_redis_client(
        redis_url,
        max_connections=pool_size,
        pool_wait_seconds=2,
        socket_timeout_seconds=2,
    )
    namespace = BudgetRedisNamespace(
        shard=TenantShardIdentity.from_tenant_database(
            environment="test",
            tenant_database=f"budget_{uuid.uuid4().hex}",
        ),
        period_start=date(2026, 8, 1),
        primary_subject_key="d" * 64,
        redis_epoch=1,
    )
    expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
    counter = _counter("e", "1")
    capacity_key = f"{namespace.prefix}:generation:{counter.generation}:counter:{counter.counter_key}"
    attempts: list[asyncio.Task[bool]] = []
    try:
        # This proves atomic admission under contention, not a cold DNS/TCP
        # connection storm. Hold every real pool connection while opening the
        # next one, then return the ready pool before starting all 500 attempts.
        async with AsyncExitStack() as connections:
            for _index in range(pool_size):
                connection = await connections.enter_async_context(redis.client())
                assert await connection.ping() is True

        await RedisBudgetRecoveryFence(redis).publish_epoch(namespace, expires_at=expires_at)
        await RedisBudgetGrantApplier(redis).apply(
            namespace=namespace,
            grant=PostgresCapacityGrant(
                grant_id=uuid.uuid4(),
                counter_key=counter.counter_key,
                generation=counter.generation,
                grant_sequence=1,
                policy_fingerprint=counter.policy_fingerprint,
                amount_usd=Decimal("250"),
                proof_digest=uuid.uuid4().hex + uuid.uuid4().hex,
                expires_at=expires_at,
            ),
        )
        escrow = RedisBudgetEscrow(redis)
        # Open every pooled connection first so the burst measures admission
        # contention rather than lazy socket setup racing the connect timeout.
        pool = redis.connection_pool
        connections = [await pool.get_connection() for _ in range(pool.max_connections)]
        for connection in connections:
            await pool.release(connection)

        async def reserve(operation_id: uuid.UUID) -> bool:
            try:
                await escrow.reserve(
                    namespace=namespace,
                    operation_id=operation_id,
                    counters=(counter,),
                    ttl_seconds=600,
                )
            except BudgetRedisCapacityDenied:
                return False
            return True

        operation_ids = tuple(uuid.uuid4() for _index in range(500))
        attempts = [asyncio.create_task(reserve(operation_id)) for operation_id in operation_ids]
        outcomes = await asyncio.gather(*attempts)

        assert sum(outcomes) == 250
        assert await redis.get(capacity_key) == "0"
        async with redis.pipeline(transaction=False) as operations:
            for operation_id in operation_ids:
                operations.hget(f"{namespace.prefix}:operation:{operation_id}", f"counter:{counter.counter_key}")
            reservations = await operations.execute()
        assert reservations == ["100000000" if accepted else None for accepted in outcomes]
    finally:
        # A setup/admission failure must not leave competing requests writing
        # after this test has removed its namespace.
        for attempt in attempts:
            if not attempt.done():
                attempt.cancel()
        await asyncio.gather(*attempts, return_exceptions=True)
        keys = [key async for key in redis.scan_iter(match=f"agentflow:budget:{namespace.hash_tag}:*")]
        if keys:
            await redis.delete(*keys)
        await redis.aclose()
