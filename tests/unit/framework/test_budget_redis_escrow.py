"""Unit proof for the atomic Redis budget escrow protocol."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import uuid

import pytest

from framework.budget.escrow import (
    BudgetRedisCapacityDenied,
    BudgetRedisFenceMismatch,
    BudgetRedisNamespace,
    PostgresCapacityGrant,
    RedisBudgetEscrow,
    RedisBudgetGrantApplier,
    RedisBudgetRefillCoordinator,
    RedisCounterReservation,
)
from framework.budget.identity import TenantShardIdentity

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.asyncio]


class _RedisStub:
    def __init__(self, result: object) -> None:
        self.result = result
        self.calls: list[tuple[object, ...]] = []

    async def eval(self, *args: object) -> object:
        self.calls.append(args)
        return self.result

    async def set(self, *args: object, **kwargs: object) -> object:
        self.calls.append((*args, kwargs))
        return self.result


def _namespace() -> BudgetRedisNamespace:
    return BudgetRedisNamespace(
        shard=TenantShardIdentity.from_tenant_database(
            environment="test",
            tenant_database="tenant_one",
        ),
        period_start=date(2026, 8, 1),
        primary_subject_key="a" * 64,
        redis_epoch=7,
    )


def _counter(key: str, amount: str = "1") -> RedisCounterReservation:
    return RedisCounterReservation(
        counter_key=key * 64,
        generation=3,
        policy_fingerprint="f" * 64,
        amount_usd=Decimal(amount),
    )


async def test_reserve_uses_one_atomic_call_for_the_complete_ordered_set() -> None:
    redis = _RedisStub([1, "reserved"])
    escrow = RedisBudgetEscrow(redis)
    operation_id = uuid.uuid4()
    result = await escrow.reserve(
        namespace=_namespace(),
        operation_id=operation_id,
        counters=(_counter("b", "2"), _counter("a", "1")),
        ttl_seconds=60,
    )

    assert not result.idempotent_replay
    assert len(redis.calls) == 1
    call = redis.calls[0]
    assert call[1] == 8  # operation + epoch + two generations + two capacities + two hard-stop keys
    keys = call[2:10]
    assert all(_namespace().hash_tag in str(key) for key in keys)
    assert str(keys[2]).endswith(f"counter:{'a' * 64}:generation")
    script = str(call[0])
    assert script.index("for index = 1, counter_count do") < script.index("redis.call('DECRBY'")


async def test_reserve_denies_without_a_second_redis_operation() -> None:
    redis = _RedisStub([0, 2, 125])
    with pytest.raises(BudgetRedisCapacityDenied) as error:
        await RedisBudgetEscrow(redis).reserve(
            namespace=_namespace(),
            operation_id=uuid.uuid4(),
            counters=(_counter("a"), _counter("b")),
            ttl_seconds=60,
        )
    assert error.value.counter_index == 1
    assert error.value.available_units == 125
    assert len(redis.calls) == 1


async def test_reserve_denies_an_active_generation_that_was_hard_stopped() -> None:
    redis = _RedisStub([-4, 1, "blocked"])
    with pytest.raises(BudgetRedisCapacityDenied) as error:
        await RedisBudgetEscrow(redis).reserve(
            namespace=_namespace(),
            operation_id=uuid.uuid4(),
            counters=(_counter("a"),),
            ttl_seconds=60,
        )
    assert error.value.counter_index == 0
    assert error.value.available_units == 0


async def test_pricing_breach_blocks_the_complete_counter_set_atomically() -> None:
    redis = _RedisStub([1, "blocked"])
    await RedisBudgetEscrow(redis).block_counters(
        namespace=_namespace(),
        counters=(_counter("b"), _counter("a")),
        ttl_seconds=600,
    )

    assert len(redis.calls) == 1
    call = redis.calls[0]
    assert call[1] == 5  # epoch + two generations + two hard-stop keys
    assert all(_namespace().hash_tag in str(key) for key in call[2:7])


async def test_reserve_fails_closed_on_epoch_or_generation_mismatch() -> None:
    redis = _RedisStub([-3, 1, "missing"])
    with pytest.raises(BudgetRedisFenceMismatch):
        await RedisBudgetEscrow(redis).reserve(
            namespace=_namespace(),
            operation_id=uuid.uuid4(),
            counters=(_counter("a"),),
            ttl_seconds=60,
        )


async def test_reconcile_cannot_return_more_than_the_original_reservation() -> None:
    counter = _counter("a", "1")
    with pytest.raises(ValueError, match="more than was reserved"):
        await RedisBudgetEscrow(_RedisStub([1, "reconciled"])).reconcile(
            namespace=_namespace(),
            operation_id=uuid.uuid4(),
            counters=(counter,),
            return_usd_by_counter={counter.counter_key: Decimal("1.00000001")},
            ttl_seconds=60,
        )


async def test_grant_application_requires_the_pre_published_epoch() -> None:
    redis = _RedisStub([-2, "epoch_mismatch"])
    grant = PostgresCapacityGrant(
        grant_id=uuid.uuid4(),
        counter_key="a" * 64,
        generation=3,
        grant_sequence=1,
        policy_fingerprint="f" * 64,
        amount_usd=Decimal("5"),
        proof_digest="e" * 64,
        expires_at=datetime.now(timezone.utc) + timedelta(days=35),
    )
    with pytest.raises(BudgetRedisFenceMismatch):
        await RedisBudgetGrantApplier(redis).apply(namespace=_namespace(), grant=grant)
    assert len(redis.calls) == 1


async def test_refill_lease_is_scoped_to_the_ordered_counter_set() -> None:
    redis = _RedisStub(True)
    coordinator = RedisBudgetRefillCoordinator(redis)
    lease = await coordinator.try_acquire(
        namespace=_namespace(),
        counter_keys=("b" * 64, "a" * 64),
        ttl_seconds=3,
    )

    assert lease is not None
    assert _namespace().prefix in lease.key
    assert ":refill:" in lease.key
    assert redis.calls[0][-1] == {"nx": True, "ex": 3}


async def test_refill_lease_contention_does_not_create_a_second_owner() -> None:
    coordinator = RedisBudgetRefillCoordinator(_RedisStub(False))
    assert (
        await coordinator.try_acquire(
            namespace=_namespace(),
            counter_keys=("a" * 64,),
            ttl_seconds=3,
        )
        is None
    )
