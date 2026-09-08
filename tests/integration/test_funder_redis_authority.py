"""One-funder authority contracts, exercised on real Redis (never provider I/O)."""

import asyncio
from dataclasses import replace
from datetime import date
from decimal import Decimal
import hashlib
import os
import time
import uuid

import pytest
import pytest_asyncio

from framework.budget.funder_authority import (
    AuthorityConflict,
    AuthorityUnavailable,
    FunderFence,
    FunderRedisAuthority,
    ReservationDenied,
    usd_units,
)
from framework.budget.identity import TenantShardIdentity

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@pytest_asyncio.fixture
async def authority():
    # Unique tenant and explicit keys: no FLUSHDB or shared-QA data changes.
    fence = FunderFence(
        shard=TenantShardIdentity.from_tenant_database(environment="test", tenant_database=f"qa_{uuid.uuid4().hex}"),
        subject_key=digest("hq"),
        period_start=date(2026, 9, 1),
        generation=uuid.uuid4(),
        policy_digest=digest("policy"),
        cap_usd=Decimal("10"),
    )
    async with FunderRedisAuthority.connect(
        os.environ.get("BUDGET_TEST_REDIS_URL", "redis://localhost:6379/15"), max_connections=8
    ) as engine:
        # Test-only fixture stands in for ES-270's privileged audited activation.
        # The runtime engine deliberately has no initialize-on-missing operation.
        await engine.redis.hset(
            fence.state_key,
            mapping={
                "schema": "1",
                "generation": str(fence.generation),
                "policy": fence.policy_digest,
                "cap": str(usd_units(fence.cap_usd)),
                "settled": "0",
                "reserved": "0",
                "active": "0",
            },
        )
        try:
            yield engine, fence
        finally:
            keys = [key async for key in engine.redis.scan_iter(match=f"{fence.prefix}:*")]
            if keys:
                await engine.redis.delete(*keys)


async def test_five_hundred_contenders_cannot_overbook_one_pool(authority):
    engine, fence = authority
    attempts = [uuid.uuid4() for _ in range(500)]
    timings = []

    async def reserve(attempt):
        started = time.perf_counter()
        try:
            return await engine.reserve(fence, attempt, digest(str(attempt)), Decimal("0.10"))
        except ReservationDenied:
            return "denied"
        finally:
            timings.append((time.perf_counter() - started) * 1000)

    results = await asyncio.gather(*(reserve(attempt) for attempt in attempts))
    assert results.count("applied") == 100
    assert results.count("denied") == 400
    state = await engine.read(fence)
    assert state.reserved_usd == Decimal("10")
    assert state.settled_usd == 0
    assert state.active_attempts == 100
    print(f"500 contenders / 8 connections: p95={sorted(timings)[474]:.2f}ms (reserve including pool wait)")
    # A retry is not permission to dispatch the same attempt a second time.
    winner = attempts[results.index("applied")]
    assert await engine.reserve(fence, winner, digest(str(winner)), Decimal("0.10")) == "existing"


async def test_settlement_release_and_corrections_are_exact_and_idempotent(authority):
    engine, fence = authority
    first, second = uuid.uuid4(), uuid.uuid4()
    for attempt in (first, second):
        await engine.reserve(fence, attempt, digest(str(attempt)), Decimal("1"))
    assert await engine.settle(fence, first, digest(str(first)), digest("outcome"), Decimal("0.2174073")) == "applied"
    assert await engine.settle(fence, first, digest(str(first)), digest("outcome"), Decimal("0.2174073")) == "existing"
    assert await engine.release(fence, second, digest(str(second)), digest("no-spend")) == "applied"
    assert await engine.release(fence, second, digest(str(second)), digest("no-spend")) == "existing"
    event = uuid.uuid4()
    assert (
        await engine.correct(fence, first, event, digest("outcome"), digest("correction"), Decimal("0.20")) == "applied"
    )
    assert (
        await engine.correct(fence, first, event, digest("outcome"), digest("correction"), Decimal("0.20"))
        == "existing"
    )
    # Original delivery can reappear after a correction; it must not restore the old charge.
    assert await engine.settle(fence, first, digest(str(first)), digest("outcome"), Decimal("0.2174073")) == "existing"
    state = await engine.read(fence)
    assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (Decimal("0.20"), 0, 0)
    with pytest.raises(AuthorityConflict):
        await engine.correct(fence, first, uuid.uuid4(), digest("outcome"), digest("stale"), Decimal("0.1"))
    assert await engine.read(fence) == state


async def test_missing_or_changed_authority_never_means_zero(authority):
    engine, fence = authority
    attempt = uuid.uuid4()
    for changed in (replace(fence, generation=uuid.uuid4()), replace(fence, policy_digest=digest("new"))):
        with pytest.raises(AuthorityUnavailable):
            await engine.reserve(changed, attempt, digest("attempt"), Decimal("1"))
    await engine.redis.delete(fence.state_key)
    with pytest.raises(AuthorityUnavailable):
        await engine.read(fence)
    with pytest.raises(AuthorityUnavailable):
        await engine.reserve(fence, attempt, digest("attempt"), Decimal("1"))
    assert not await engine.redis.exists(fence.state_key)


async def test_conflicting_retry_does_not_change_exposure(authority):
    engine, fence = authority
    attempt = uuid.uuid4()
    await engine.reserve(fence, attempt, digest("attempt"), Decimal("1"))
    for evidence, amount in ((digest("changed"), Decimal("1")), (digest("attempt"), Decimal("2"))):
        with pytest.raises(AuthorityConflict):
            await engine.reserve(fence, attempt, evidence, amount)
    assert (await engine.read(fence)).reserved_usd == 1


async def test_unknown_attempt_keeps_reservation_without_expiry(authority):
    engine, fence = authority
    attempt = uuid.uuid4()
    await engine.reserve(fence, attempt, digest("unknown"), Decimal("1"))
    assert await engine.redis.ttl(fence.attempt_key(attempt)) == -1
    assert (await engine.read(fence)).reserved_usd == 1


async def test_read_and_settle_validate_state_before_any_write(authority):
    engine, fence = authority
    attempt = uuid.uuid4()
    await engine.reserve(fence, attempt, digest("attempt"), Decimal("1"))
    await engine.redis.hdel(fence.state_key, "settled")
    before = await engine.redis.hgetall(fence.state_key)
    with pytest.raises(AuthorityUnavailable):
        await engine.settle(fence, attempt, digest("attempt"), digest("outcome"), Decimal("0.2"))
    assert await engine.redis.hgetall(fence.state_key) == before


async def test_lost_settlement_reply_retries_without_double_charge(authority, monkeypatch):
    engine, fence = authority
    attempt = uuid.uuid4()
    await engine.reserve(fence, attempt, digest("attempt"), Decimal("1"))
    script = engine._script

    async def commit_then_disconnect(**kwargs):
        await script(**kwargs)
        raise ConnectionError("lost reply after Redis committed")

    with monkeypatch.context() as patch:
        patch.setattr(engine, "_script", commit_then_disconnect)
        with pytest.raises(AuthorityUnavailable):
            await engine.settle(fence, attempt, digest("attempt"), digest("outcome"), Decimal("0.2"))
    assert await engine.settle(fence, attempt, digest("attempt"), digest("outcome"), Decimal("0.2")) == "existing"
    state = await engine.read(fence)
    assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (Decimal("0.2"), 0, 0)


async def test_generation_change_fences_late_settlement(authority):
    engine, fence = authority
    attempt = uuid.uuid4()
    await engine.reserve(fence, attempt, digest("attempt"), Decimal("1"))
    await engine.redis.hset(fence.state_key, "generation", str(uuid.uuid4()))
    before = await engine.redis.hgetall(fence.state_key)
    with pytest.raises(AuthorityUnavailable):
        await engine.settle(fence, attempt, digest("attempt"), digest("outcome"), Decimal("0.2"))
    assert await engine.redis.hgetall(fence.state_key) == before


async def test_actual_over_ceiling_is_retained_and_denies_new_admission(authority):
    engine, fence = authority
    attempt, pending = uuid.uuid4(), uuid.uuid4()
    for key in (attempt, pending):
        await engine.reserve(fence, key, digest(str(key)), Decimal("1"))
    await engine.settle(fence, attempt, digest(str(attempt)), digest("outcome"), Decimal("11"))
    state = await engine.read(fence)
    assert (state.settled_usd, state.reserved_usd, state.available_usd) == (11, 1, 0)
    with pytest.raises(ReservationDenied):
        await engine.reserve(fence, uuid.uuid4(), digest("new"), Decimal("0.01"))


async def test_tenants_funders_and_months_have_independent_same_slot_keys(authority):
    from redis.cluster import key_slot

    engine, fence = authority
    variants = (
        replace(fence, subject_key=digest("independent_location")),
        replace(fence, period_start=date(2026, 10, 1)),
        replace(
            fence,
            shard=TenantShardIdentity.from_tenant_database(
                environment="test", tenant_database=f"qa_{uuid.uuid4().hex}"
            ),
        ),
    )
    template = await engine.redis.hgetall(fence.state_key)
    try:
        for other in variants:
            await engine.redis.hset(other.state_key, mapping=template)
        attempt = uuid.uuid4()
        for index, item in enumerate((fence, *variants)):
            keys = (item.state_key, item.attempt_key(attempt), item.correction_key(attempt))
            assert len({key_slot(key.encode()) for key in keys}) == 1
            await engine.reserve(item, attempt, digest("same-attempt"), Decimal(index + 1))
        assert len({item.prefix for item in (fence, *variants)}) == 4
        for index, item in enumerate((fence, *variants)):
            assert (await engine.read(item)).reserved_usd == index + 1
    finally:
        for other in variants:
            keys = [key async for key in engine.redis.scan_iter(match=f"{other.prefix}:*")]
            if keys:
                await engine.redis.delete(*keys)


async def test_correction_and_new_reservations_preserve_each_other(authority):
    engine, fence = authority
    attempt = uuid.uuid4()
    await engine.reserve(fence, attempt, digest("attempt"), Decimal("1"))
    await engine.settle(fence, attempt, digest("attempt"), digest("outcome"), Decimal("1"))
    await asyncio.gather(
        engine.correct(fence, attempt, uuid.uuid4(), digest("outcome"), digest("corrected"), Decimal("0.5")),
        *(engine.reserve(fence, uuid.uuid4(), digest(str(i)), Decimal("0.01")) for i in range(100)),
    )
    state = await engine.read(fence)
    assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (Decimal("0.5"), 1, 100)


async def test_expiring_state_is_not_ready(authority):
    engine, fence = authority
    await engine.redis.expire(fence.state_key, 600)
    with pytest.raises(AuthorityUnavailable):
        await engine.read(fence)


async def test_exact_money_at_maximum_and_overflow_does_not_partially_settle(authority):
    from framework.budget.funder_authority import MAX_UNITS, SCALE

    engine, fence = authority
    maximum = Decimal(MAX_UNITS) / SCALE
    fence = replace(fence, cap_usd=maximum)
    await engine.redis.hset(fence.state_key, "cap", str(MAX_UNITS))
    attempt, other = uuid.uuid4(), uuid.uuid4()
    await engine.reserve(fence, attempt, digest("first"), maximum - Decimal("0.00000001"))
    await engine.reserve(fence, other, digest("other"), Decimal("0.00000001"))
    before = await engine.read(fence)
    with pytest.raises(AuthorityUnavailable):
        await engine.settle(fence, attempt, digest("first"), digest("outcome"), maximum)
    assert await engine.read(fence) == before
    await engine.settle(fence, attempt, digest("first"), digest("outcome"), maximum - Decimal("0.00000001"))
    state = await engine.read(fence)
    assert state.settled_usd + state.reserved_usd == maximum


async def test_registered_script_recovers_noscript_without_resetting_counters(authority):
    engine, fence = authority
    attempt = uuid.uuid4()
    await engine.reserve(fence, attempt, digest("attempt"), Decimal("1"))
    # Force this client's cache miss, without flushing scripts for other users.
    engine._script.sha = "0" * 40
    assert await engine.settle(fence, attempt, digest("attempt"), digest("outcome"), Decimal("0.2")) == "applied"
    assert (await engine.read(fence)).settled_usd == Decimal("0.2")


async def test_pool_exhaustion_fails_closed_and_does_not_make_a_second_pool(authority):
    engine, fence = authority
    pool = engine.redis.connection_pool
    connections = [await pool.get_connection() for _ in range(8)]
    try:
        with pytest.raises(AuthorityUnavailable):
            await engine.reserve(fence, uuid.uuid4(), digest("attempt"), Decimal("1"))
        assert pool.max_connections == 8
    finally:
        for connection in connections:
            await pool.release(connection)
    assert (await engine.read(fence)).reserved_usd == 0
