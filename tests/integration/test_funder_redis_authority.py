"""One-funder authority contracts, exercised on real Redis (never provider I/O)."""

import asyncio
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from datetime import date
from decimal import Decimal
import hashlib
import os
import subprocess
import tempfile
import time
from urllib.parse import urlsplit, urlunsplit
import uuid

import pytest
import pytest_asyncio
from redis.exceptions import ConnectionError as RedisConnectionError, OutOfMemoryError, ResponseError

from agentflow_core.budget.funder_authority import (
    AuthorityConflict,
    AuthorityUnavailable,
    FunderFence,
    FunderRedisAuthority,
    ReservationDenied,
)
from agentflow_core.budget.identity import TenantShardIdentity
from agentflow_core.utils.usd import usd_units

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@asynccontextmanager
async def initialized_authority(url):
    # Unique tenant and explicit keys: no FLUSHDB or shared-QA data changes.
    fence = FunderFence(
        shard=TenantShardIdentity.from_tenant_database(environment="test", tenant_database=f"qa_{uuid.uuid4().hex}"),
        subject_key=digest("hq"),
        period_start=date(2026, 9, 1),
        generation=uuid.uuid4(),
        policy_digest=digest("policy"),
        cap_usd=Decimal("10"),
    )
    async with FunderRedisAuthority.connect(url, max_connections=8) as engine:
        # Test-only fixture stands in for privileged audited activation.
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


@pytest_asyncio.fixture
async def authority():
    async with initialized_authority(os.environ.get("BUDGET_TEST_REDIS_URL", "redis://localhost:6379/15")) as pair:
        yield pair


async def test_concurrent_over_cap_reservations_admit_only_the_cap_and_settle_once(authority):
    engine, fence = authority
    attempts = [uuid.uuid4() for _ in range(12)]
    results = await asyncio.gather(
        *(engine.reserve(fence, attempt, digest(str(attempt)), Decimal("1")) for attempt in attempts),
        return_exceptions=True,
    )
    assert results.count("applied") == 10
    assert sum(isinstance(result, ReservationDenied) for result in results) == 2
    admitted = [attempt for attempt, result in zip(attempts, results, strict=True) if result == "applied"]
    state = await engine.read(fence)
    assert (state.reserved_usd, state.active_attempts) == (10, 10)
    for attempt in admitted:
        assert await engine.reserve(fence, attempt, digest(str(attempt)), Decimal("1")) == "existing"
        with pytest.raises(AuthorityConflict):
            await engine.reserve(fence, attempt, digest("different"), Decimal("1"))
        assert await engine.settle(fence, attempt, digest(str(attempt)), digest("outcome"), Decimal("1")) == "applied"
        assert await engine.settle(fence, attempt, digest(str(attempt)), digest("outcome"), Decimal("1")) == "existing"
    state = await engine.read(fence)
    assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (10, 0, 0)
    with pytest.raises(ReservationDenied):
        await engine.reserve(fence, uuid.uuid4(), digest("next"), Decimal("1"))


async def test_zero_hold_is_admitted_under_cap_and_denied_at_or_over_cap(authority):
    engine, fence = authority
    free = uuid.uuid4()
    assert await engine.reserve(fence, free, digest("free"), Decimal("0")) == "applied"
    assert await engine.settle(fence, free, digest("free"), digest("outcome"), Decimal("0.25")) == "applied"
    # A priced model is refused at the cap, so a free one must be too: its
    # settlement can still record a real provider charge.
    await engine.redis.hset(fence.state_key, "settled", str(usd_units(fence.cap_usd)))
    with pytest.raises(ReservationDenied):
        await engine.reserve(fence, uuid.uuid4(), digest("at-cap"), Decimal("0"))
    await engine.redis.hset(fence.state_key, "settled", str(usd_units(fence.cap_usd) + 1))
    with pytest.raises(ReservationDenied):
        await engine.reserve(fence, uuid.uuid4(), digest("over-cap"), Decimal("0"))


async def test_cap_change_preserves_holds_and_fences_old_admission(authority):
    engine, old = authority
    first = uuid.uuid4()
    await engine.reserve(old, first, digest("first"), Decimal("10"))
    with pytest.raises(ReservationDenied):
        await engine.reserve(old, uuid.uuid4(), digest("denied"), Decimal("1"))

    raised = replace(old, policy_digest=digest("raised"), cap_usd=Decimal("12"))
    assert await engine.update_policy(old, raised, recovery_epoch=1) == "applied"
    assert await engine.update_policy(old, raised, recovery_epoch=1) == "existing"
    with pytest.raises(AuthorityUnavailable):
        await engine.reserve(old, uuid.uuid4(), digest("old-policy"), Decimal("1"))

    async def compete():
        try:
            return await engine.reserve(raised, uuid.uuid4(), digest("competing"), Decimal("1"))
        except ReservationDenied:
            return "denied"

    results = await asyncio.gather(*(compete() for _ in range(8)))
    assert results.count("applied") == 2
    assert results.count("denied") == 6
    state = await engine.read(raised)
    assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (0, 12, 3)
    # A retained attempt from before the policy change still settles exactly.
    await engine.settle(raised, first, digest("first"), digest("receipt"), Decimal("3"))
    lowered = replace(raised, policy_digest=digest("lowered"), cap_usd=Decimal("1"))
    await engine.update_policy(raised, lowered, recovery_epoch=2)
    state = await engine.read(lowered)
    assert (state.settled_usd, state.reserved_usd, state.active_attempts, state.available_usd) == (3, 2, 2, 0)
    with pytest.raises(AuthorityUnavailable):
        await engine.update_policy(old, raised, recovery_epoch=1)
    with pytest.raises(ReservationDenied):
        await engine.reserve(lowered, uuid.uuid4(), digest("over-cap"), Decimal("1"))


async def test_policy_update_never_initializes_missing_or_blocked_authority(authority):
    engine, old = authority
    target = replace(old, policy_digest=digest("raised"), cap_usd=Decimal("12"))
    await engine.redis.hset(old.state_key, "blocked", "operator")
    before = await engine.redis.hgetall(old.state_key)
    with pytest.raises(AuthorityUnavailable):
        await engine.update_policy(old, target, recovery_epoch=1)
    assert await engine.redis.hgetall(old.state_key) == before
    await engine.redis.delete(old.state_key)
    with pytest.raises(AuthorityUnavailable):
        await engine.update_policy(old, target, recovery_epoch=1)
    assert await engine.redis.exists(old.state_key) == 0


async def test_known_no_spend_before_reserve_reply_blocks_late_reservation(authority):
    engine, fence = authority
    attempt = uuid.uuid4()
    assert await engine.release(fence, attempt, digest("prepared"), digest("rejected")) == "applied"
    assert await engine.release(fence, attempt, digest("prepared"), digest("rejected")) == "existing"
    with pytest.raises(AuthorityConflict):
        await engine.reserve(fence, attempt, digest("prepared"), Decimal("1"))
    state = await engine.read(fence)
    assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (0, 0, 0)


@contextmanager
def _pressure_server(policy):
    # CONFIG SET must only reach a fresh, test-owned Redis. Preflight runs
    # inside Docker with the Redis 7 binary and no access to the host daemon.
    options = ["--save", "", "--appendonly", "no", "--maxmemory-policy", policy]
    if binary := os.environ.get("AGENTFLOW_TEST_REDIS_SERVER"):
        with tempfile.TemporaryDirectory(prefix="af-pressure-", dir="/tmp") as directory:
            socket = f"{directory}/redis.sock"
            with subprocess.Popen([binary, "--port", "0", "--unixsocket", socket, *options]) as process:
                try:
                    yield f"unix://{socket}"
                finally:
                    process.terminate()
        return

    name = f"funder-pressure-{uuid.uuid4().hex}"
    subprocess.run(
        [
            "docker",
            "run",
            "--detach",
            "--name",
            name,
            "--publish",
            "127.0.0.1::6379",
            "redis:7",
            "redis-server",
            *options,
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    try:
        address = subprocess.run(
            ["docker", "port", name, "6379/tcp"], check=True, capture_output=True, text=True, timeout=10
        ).stdout.strip()
        yield f"redis://{address}/0"
    finally:
        subprocess.run(["docker", "rm", "--force", name], check=True, capture_output=True, timeout=10)


@pytest_asyncio.fixture(params=["noeviction", "volatile-lru"])
async def pressure_authority(request):
    import redis.asyncio as aioredis

    with _pressure_server(request.param) as url:
        async with aioredis.Redis.from_url(url, decode_responses=True, socket_connect_timeout=1) as admin:
            async with asyncio.timeout(10):
                while True:
                    try:
                        await admin.ping()
                        break
                    except RedisConnectionError:
                        await asyncio.sleep(0.05)
            async with initialized_authority(url) as pair:
                yield *pair, admin, request.param


async def test_memory_pressure_preserves_authority_and_retries_without_double_accounting(pressure_authority):
    engine, fence, admin, policy = pressure_authority
    first, second, third, fourth = [uuid.uuid4() for _ in range(4)]
    for attempt in (first, second, third):
        await engine.reserve(fence, attempt, digest(str(attempt)), Decimal("1"))
    await engine.settle(fence, first, digest(str(first)), digest("settled"), Decimal("0.3"))
    correction = uuid.uuid4()
    await engine.correct(fence, first, correction, digest("settled"), digest("corrected"), Decimal("0.2"))
    keys = [fence.state_key, *(fence.attempt_key(a) for a in (first, second, third)), fence.correction_key(correction)]
    before = {key: await admin.hgetall(key) for key in keys}
    assert [await admin.pttl(key) for key in keys] == [-1] * len(keys)

    # Reproduce a shared instance full of TTL-bearing cache/legacy receipt keys.
    used = (await admin.info("memory"))["used_memory"]
    await admin.config_set("maxmemory", used + 512 * 1024)
    try:
        for index in range(128):
            try:
                await admin.set(f"cache:{index}", "x" * 16384, ex=3600)
            except OutOfMemoryError:
                assert policy == "noeviction"
                break
        if policy == "volatile-lru":
            assert (await admin.info("stats"))["evicted_keys"] > 0
        else:
            assert (await admin.info("stats"))["evicted_keys"] == 0
        assert {key: await admin.hgetall(key) for key in keys} == before
        assert [await admin.pttl(key) for key in keys] == [-1] * len(keys)

        next_correction = uuid.uuid4()

        async def reserve():
            return await engine.reserve(fence, fourth, digest(str(fourth)), Decimal("1"))

        async def settle():
            return await engine.settle(fence, second, digest(str(second)), digest("second"), Decimal("0.4"))

        async def release():
            return await engine.release(fence, third, digest(str(third)), digest("no-spend"))

        async def correct():
            return await engine.correct(
                fence, first, next_correction, digest("corrected"), digest("next"), Decimal("0.1")
            )

        # Even after every eligible cache key can be evicted, persistent state
        # alone exceeds this limit. No operation may partially change balances
        # or create a receipt before returning unavailable.
        await admin.config_set("maxmemory", 1)
        for operation in (reserve, settle, release, correct):
            with pytest.raises(AuthorityUnavailable, match="retry the same evidence") as error:
                await operation()
            assert isinstance(error.value.__cause__, OutOfMemoryError)
            assert {key: await admin.hgetall(key) for key in keys} == before
            assert await admin.exists(fence.attempt_key(fourth), fence.correction_key(next_correction)) == 0
    finally:
        await admin.config_set("maxmemory", 0)

    # The same-evidence retry after capacity recovers applies each outcome
    # once, using the SAME identities that received OOM (no replacement IDs).
    for operation in (reserve, settle, release, correct):
        assert await operation() == "applied"
        assert await operation() == "existing"
    state = await engine.read(fence)
    assert state.settled_usd == Decimal("0.5")
    assert state.reserved_usd == Decimal("1")
    assert state.active_attempts == 1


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

    # Open every pooled connection first so the burst measures reservation
    # contention rather than lazy socket setup racing the connect timeout.
    pool = engine.redis.connection_pool
    connections = [await pool.get_connection() for _ in range(pool.max_connections)]
    for connection in connections:
        await pool.release(connection)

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


async def test_authority_starts_and_reads_fenced_state_when_config_is_forbidden(authority):
    engine, fence = authority
    username, password = f"budget_{uuid.uuid4().hex}", uuid.uuid4().hex
    url = urlsplit(os.environ.get("BUDGET_TEST_REDIS_URL", "redis://localhost:6379/15"))
    restricted_url = urlunsplit(url._replace(netloc=f"{username}:{password}@{url.netloc.rsplit('@', 1)[-1]}"))
    # The fixture's operator connection owns this temporary ACL user. Runtime
    # can read INFO but cannot use CONFIG, as on managed Redis services.
    await engine.redis.execute_command("ACL", "SETUSER", username, "on", f">{password}", "~*", "+@all", "-config")
    try:
        async with FunderRedisAuthority.connect(restricted_url, max_connections=2) as restricted:
            with pytest.raises(ResponseError):
                await restricted.redis.execute_command("CONFIG GET", "maxmemory-policy")
            state = await restricted.read(fence)
            assert (state.fence, state.settled_usd, state.reserved_usd, state.active_attempts) == (fence, 0, 0, 0)
    finally:
        await engine.redis.execute_command("ACL", "DELUSER", username)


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
    from agentflow_core.utils.usd import MAX_UNITS, SCALE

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
    # The wait for a connection ends before the operation's own 3 s deadline. Shortened here: only its end matters.
    assert pool.timeout == 2
    pool.timeout = 0.05
    connections = [await pool.get_connection() for _ in range(8)]
    try:
        with pytest.raises(AuthorityUnavailable):
            await engine.reserve(fence, uuid.uuid4(), digest("attempt"), Decimal("1"))
        assert pool.max_connections == 8
    finally:
        for connection in connections:
            await pool.release(connection)
    assert (await engine.read(fence)).reserved_usd == 0
