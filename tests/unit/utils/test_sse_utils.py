"""Unit tests for SSE slot acquisition helpers."""

import asyncio
import json

import pytest

from framework.agents.trace_phases import TracePhase
from framework.context.tool_context import clear_context
from framework.models.executable import Event, ExecutionContext
from framework.utils import sse as sse_utils
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def reset_sse_slot_context():
    sse_utils._current_sse_slot_lease_id.set(None)
    clear_context()
    yield
    sse_utils._current_sse_slot_lease_id.set(None)
    clear_context()


class _FakeRedis:
    def __init__(self):
        self.zsets: dict[str, dict[str, float]] = {}
        self.expirations: dict[str, int] = {}
        self.raise_on_expire = False
        self.raise_on_zrem = False

    async def eval(
        self,
        _script: str,
        _numkeys: int,
        key: str,
        now: float,
        stale_before: float,
        limit: int,
        lease_id: str,
        ttl: int,
    ) -> int:
        zset = self.zsets.setdefault(key, {})
        for member, score in list(zset.items()):
            if score <= stale_before:
                zset.pop(member, None)
        if len(zset) >= limit:
            await self.expire(key, ttl)
            return 0
        zset[lease_id] = now
        await self.expire(key, ttl)
        return 1

    async def zrem(self, key: str, member: str) -> int:
        if self.raise_on_zrem:
            raise RuntimeError("zrem unavailable")
        return int(self.zsets.get(key, {}).pop(member, None) is not None)

    async def zcard(self, key: str) -> int:
        return len(self.zsets.get(key, {}))

    async def expire(self, key: str, seconds: int) -> None:
        if self.raise_on_expire:
            raise RuntimeError("expire unavailable")
        self.expirations[key] = seconds

    async def delete(self, key: str) -> None:
        self.zsets.pop(key, None)


@pytest.mark.asyncio
async def test_try_acquire_sse_slot_succeeds_when_capacity_available(monkeypatch):
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)

    acquired = await sse_utils.try_acquire_sse_slot()

    assert acquired is True
    assert semaphore.locked() is True


@pytest.mark.asyncio
async def test_try_acquire_sse_slot_respects_distributed_capacity(monkeypatch):
    redis = _FakeRedis()
    semaphore = asyncio.Semaphore(2)
    monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)
    monkeypatch.setattr(sse_utils, "_MAX_SSE_CONNECTIONS", 1)

    async def _get_sse_redis():
        return redis

    monkeypatch.setattr(sse_utils, "_get_sse_redis", _get_sse_redis)

    assert await sse_utils.try_acquire_sse_slot() is True
    assert await sse_utils.try_acquire_sse_slot() is False
    assert await redis.zcard(sse_utils._DISTRIBUTED_SSE_SLOT_KEY) == 1

    sse_utils.release_sse_slot()
    await asyncio.sleep(0)

    assert sse_utils._DISTRIBUTED_SSE_SLOT_KEY not in redis.zsets
    assert await sse_utils.try_acquire_sse_slot() is True
    sse_utils.release_sse_slot()
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_try_acquire_sse_slot_uses_explicit_tenant_user_when_context_unset(monkeypatch):
    """Endpoint handlers acquire SSE slots BEFORE
    ``set_request_tool_context`` populates the contextvars; the function
    must therefore accept explicit ``tenant_id`` / ``user_id`` and
    create the per-tenant + per-user Redis keys from those, not from
    ``get_tenant_id()`` / ``get_user_id()`` (which would return ``None``
    and silently degrade to global-only enforcement).
    """
    redis = _FakeRedis()
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)
    monkeypatch.setattr(sse_utils, "_MAX_SSE_CONNECTIONS", 5)
    monkeypatch.setattr(sse_utils, "_MAX_SSE_CONNECTIONS_PER_TENANT", 5)
    monkeypatch.setattr(sse_utils, "_MAX_SSE_CONNECTIONS_PER_USER", 5)
    # Deliberately NOT calling ```` — the regression
    # this test pins is exactly that the contextvars aren't populated
    # at the SSE-acquire moment.

    async def _get_sse_redis():
        return redis

    monkeypatch.setattr(sse_utils, "_get_sse_redis", _get_sse_redis)

    assert (
        await sse_utils.try_acquire_sse_slot(
            tenant_id="tenant-a",
            user_id=canonical_test_user_id("auth0|owner"),
        )
        is True
    )

    expected_keys = {
        sse_utils._DISTRIBUTED_SSE_SLOT_KEY,
        f"{sse_utils._DISTRIBUTED_SSE_SLOT_KEY}:tenant:tenant-a",
        f"{sse_utils._DISTRIBUTED_SSE_SLOT_KEY}:tenant:tenant-a:user:{canonical_test_user_id('auth0|owner')}",
    }
    assert set(redis.zsets) == expected_keys

    sse_utils.release_sse_slot()
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_release_sse_slot_releases_all_scoped_distributed_leases(monkeypatch):
    redis = _FakeRedis()
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)
    monkeypatch.setattr(sse_utils, "_MAX_SSE_CONNECTIONS", 5)
    monkeypatch.setattr(sse_utils, "_MAX_SSE_CONNECTIONS_PER_TENANT", 5)
    monkeypatch.setattr(sse_utils, "_MAX_SSE_CONNECTIONS_PER_USER", 5)
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("auth0|owner"))

    async def _get_sse_redis():
        return redis

    monkeypatch.setattr(sse_utils, "_get_sse_redis", _get_sse_redis)

    assert await sse_utils.try_acquire_sse_slot() is True
    expected_keys = {
        sse_utils._DISTRIBUTED_SSE_SLOT_KEY,
        f"{sse_utils._DISTRIBUTED_SSE_SLOT_KEY}:tenant:tenant-a",
        f"{sse_utils._DISTRIBUTED_SSE_SLOT_KEY}:tenant:tenant-a:user:{canonical_test_user_id('auth0|owner')}",
    }
    assert set(redis.zsets) == expected_keys
    active_counts = [await redis.zcard(key) for key in expected_keys]
    assert active_counts == [1, 1, 1]

    sse_utils.release_sse_slot()
    await asyncio.sleep(0)

    assert not any(redis.zsets.get(key) for key in expected_keys)


@pytest.mark.asyncio
async def test_try_acquire_sse_slot_rolls_back_distributed_count_after_post_incr_failure(monkeypatch):
    redis = _FakeRedis()
    redis.raise_on_expire = True
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)

    async def _get_sse_redis():
        return redis

    monkeypatch.setattr(sse_utils, "_get_sse_redis", _get_sse_redis)

    assert await sse_utils.try_acquire_sse_slot() is True
    assert sse_utils._DISTRIBUTED_SSE_SLOT_KEY not in redis.zsets

    sse_utils.release_sse_slot()


@pytest.mark.asyncio
async def test_local_only_sse_release_does_not_release_another_task_distributed_slot(monkeypatch):
    redis = _FakeRedis()
    semaphore = asyncio.Semaphore(2)
    monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)
    monkeypatch.setattr(sse_utils, "_MAX_SSE_CONNECTIONS", 2)

    async def _get_sse_redis():
        return redis

    monkeypatch.setattr(sse_utils, "_get_sse_redis", _get_sse_redis)

    first_acquired = asyncio.Event()
    release_first = asyncio.Event()
    second_acquired = asyncio.Event()
    release_second = asyncio.Event()

    async def first_stream():
        assert await sse_utils.try_acquire_sse_slot() is True
        first_acquired.set()
        await release_first.wait()
        sse_utils.release_sse_slot()

    async def second_stream():
        assert await sse_utils.try_acquire_sse_slot() is True
        second_acquired.set()
        await release_second.wait()
        sse_utils.release_sse_slot()

    first_task = asyncio.create_task(first_stream())
    await asyncio.wait_for(first_acquired.wait(), timeout=0.2)
    assert await redis.zcard(sse_utils._DISTRIBUTED_SSE_SLOT_KEY) == 1

    redis.raise_on_expire = True
    second_task = asyncio.create_task(second_stream())
    await asyncio.wait_for(second_acquired.wait(), timeout=0.2)
    assert await redis.zcard(sse_utils._DISTRIBUTED_SSE_SLOT_KEY) == 1

    release_second.set()
    await second_task
    await asyncio.sleep(0)
    assert await redis.zcard(sse_utils._DISTRIBUTED_SSE_SLOT_KEY) == 1

    redis.raise_on_expire = False
    release_first.set()
    await first_task
    await asyncio.sleep(0)
    assert sse_utils._DISTRIBUTED_SSE_SLOT_KEY not in redis.zsets


@pytest.mark.asyncio
async def test_try_acquire_sse_slot_uses_local_capacity_when_distributed_rollback_fails(monkeypatch):
    redis = _FakeRedis()
    redis.raise_on_expire = True
    redis.raise_on_zrem = True
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)

    async def _get_sse_redis():
        return redis

    monkeypatch.setattr(sse_utils, "_get_sse_redis", _get_sse_redis)

    assert await sse_utils.try_acquire_sse_slot() is True
    assert semaphore.locked() is True
    sse_utils.release_sse_slot()


@pytest.mark.asyncio
async def test_try_acquire_sse_slot_uses_local_capacity_when_distributed_capacity_check_fails(monkeypatch):
    redis = _FakeRedis()
    redis.raise_on_expire = True
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)
    monkeypatch.setattr(sse_utils, "_MAX_SSE_CONNECTIONS", 1)
    redis.zsets[sse_utils._DISTRIBUTED_SSE_SLOT_KEY] = {"existing": sse_utils.time.time()}

    async def _get_sse_redis():
        return redis

    monkeypatch.setattr(sse_utils, "_get_sse_redis", _get_sse_redis)

    assert await sse_utils.try_acquire_sse_slot() is True
    assert await redis.zcard(sse_utils._DISTRIBUTED_SSE_SLOT_KEY) == 1
    assert semaphore.locked() is True
    sse_utils.release_sse_slot()


@pytest.mark.asyncio
async def test_try_acquire_sse_slot_releases_local_slot_on_cancelled_distributed_acquire(monkeypatch):
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)

    async def _cancelled_distributed_acquire(**_kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(sse_utils, "_try_acquire_distributed_sse_slot", _cancelled_distributed_acquire)

    with pytest.raises(asyncio.CancelledError):
        await sse_utils.try_acquire_sse_slot()

    assert semaphore.locked() is False


@pytest.mark.asyncio
async def test_try_acquire_sse_slot_removes_stale_distributed_leases(monkeypatch):
    redis = _FakeRedis()
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)
    monkeypatch.setattr(sse_utils, "_MAX_SSE_CONNECTIONS", 1)
    redis.zsets[sse_utils._DISTRIBUTED_SSE_SLOT_KEY] = {
        "stale": sse_utils.time.time() - sse_utils._DISTRIBUTED_SSE_SLOT_TTL_SECONDS - 1
    }

    async def _get_sse_redis():
        return redis

    monkeypatch.setattr(sse_utils, "_get_sse_redis", _get_sse_redis)

    assert await sse_utils.try_acquire_sse_slot() is True
    assert "stale" not in redis.zsets[sse_utils._DISTRIBUTED_SSE_SLOT_KEY]
    assert await redis.zcard(sse_utils._DISTRIBUTED_SSE_SLOT_KEY) == 1

    sse_utils.release_sse_slot()
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_try_acquire_sse_slot_returns_false_when_at_capacity(monkeypatch):
    semaphore = asyncio.Semaphore(1)
    await semaphore.acquire()  # exhaust available capacity
    monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)

    acquired = await asyncio.wait_for(sse_utils.try_acquire_sse_slot(), timeout=0.05)

    assert acquired is False
    assert semaphore.locked() is True


@pytest.mark.asyncio
async def test_try_acquire_sse_slot_uses_non_zero_timeout_with_wait_for(monkeypatch):
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)

    original_wait_for = sse_utils.asyncio.wait_for

    async def _guarded_wait_for(awaitable, timeout):
        # Simulate Python 3.14 zero-timeout behavior: timeout=0.0 can fail
        # even when semaphore capacity is available.
        if timeout == 0.0:
            raise asyncio.TimeoutError()
        return await original_wait_for(awaitable, timeout=timeout)

    monkeypatch.setattr(sse_utils.asyncio, "wait_for", _guarded_wait_for)

    acquired = await sse_utils.try_acquire_sse_slot()

    assert acquired is True


@pytest.mark.asyncio
async def test_release_sse_slot_allows_next_acquire(monkeypatch):
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)

    assert await sse_utils.try_acquire_sse_slot() is True
    assert await sse_utils.try_acquire_sse_slot() is False

    sse_utils.release_sse_slot()

    assert await sse_utils.try_acquire_sse_slot() is True


@pytest.mark.asyncio
async def test_release_sse_slot_survives_cleared_asyncio_module(monkeypatch):
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)
    sse_utils._current_sse_slot_lease_id.set(((("scope", "lease"),),))
    await semaphore.acquire()

    monkeypatch.setattr(sse_utils, "asyncio", None)

    sse_utils.release_sse_slot()

    assert semaphore.locked() is False


@pytest.mark.asyncio
async def test_sse_generator_exit_survives_cleared_asyncio_module(monkeypatch):
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)
    sse_utils._current_sse_slot_lease_id.set(((("scope", "lease"),),))
    await semaphore.acquire()

    async def event_generator():
        yield {"event": "never"}

    response = sse_utils.create_sse_response(event_generator())
    iterator = response.body_iterator
    assert await anext(iterator) == "retry: 5000\n\n"

    monkeypatch.setattr(sse_utils, "asyncio", None)

    await iterator.aclose()

    assert semaphore.locked() is False


@pytest.mark.asyncio
async def test_create_sse_response_emits_id_for_event_seq(monkeypatch):
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)

    async def event_generator():
        yield Event.start(call_id="call_1", name="Agent", role="agent", input={}, seq=42)

    assert await sse_utils.try_acquire_sse_slot() is True
    response = sse_utils.create_sse_response(event_generator())

    chunks = [chunk async for chunk in response.body_iterator]

    assert chunks[0] == "retry: 5000\n\n"
    assert chunks[1].startswith("id: 42\ndata: ")


@pytest.mark.asyncio
async def test_create_sse_response_hides_trace_phase_events_by_default(monkeypatch):
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)
    context = ExecutionContext(call_id="call_1", root_call_id="call_1", conversation_id="conv_1")
    phase = TracePhase.start(context, "open_provider_stream", "Prepare/open provider stream")

    async def event_generator():
        yield phase.start_event()
        yield Event.delta(call_id="call_1", root_call_id="call_1", content="visible", seq=context.next_seq())
        yield phase.end_event(context)

    assert await sse_utils.try_acquire_sse_slot() is True
    response = sse_utils.create_sse_response(event_generator())

    chunks = [chunk async for chunk in response.body_iterator]

    data_chunks = [chunk for chunk in chunks if chunk.startswith("id:")]
    assert len(data_chunks) == 1
    assert '"content":"visible"' in data_chunks[0]
    assert "trace_phase" not in "".join(chunks)


@pytest.mark.asyncio
async def test_create_sse_response_includes_trace_phase_events_when_requested(monkeypatch):
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)
    context = ExecutionContext(call_id="call_1", root_call_id="call_1", conversation_id="conv_1")
    phase = TracePhase.start(context, "open_provider_stream", "Prepare/open provider stream")

    async def event_generator():
        yield phase.start_event()
        yield Event.delta(call_id="call_1", root_call_id="call_1", content="visible", seq=context.next_seq())
        yield phase.end_event(context)

    assert await sse_utils.try_acquire_sse_slot() is True
    response = sse_utils.create_sse_response(event_generator(), include_trace_phases=True)

    chunks = [chunk async for chunk in response.body_iterator]

    data_chunks = [chunk for chunk in chunks if chunk.startswith("id:")]
    assert len(data_chunks) == 3
    assert '"trace_phase":true' in "".join(chunks)


@pytest.mark.asyncio
async def test_create_sse_response_releases_slot_when_closed_after_retry_frame(monkeypatch):
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)

    async def event_generator():
        await asyncio.sleep(60)
        yield {"type": "never"}

    assert await sse_utils.try_acquire_sse_slot() is True
    response = sse_utils.create_sse_response(event_generator(), cancel_on_disconnect=False)

    iterator = response.body_iterator
    assert await anext(iterator) == "retry: 5000\n\n"
    await iterator.aclose()

    assert semaphore.locked() is False


@pytest.mark.asyncio
async def test_create_sse_response_releases_slot_when_metrics_initialization_fails(monkeypatch):
    from framework.observability import metrics as metrics_mod

    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)

    def _raise_metrics_error():
        raise RuntimeError("metrics unavailable")

    monkeypatch.setattr(metrics_mod.MetricsClient, "get", classmethod(lambda _cls: _raise_metrics_error()))

    async def event_generator():
        yield Event.start(call_id="call_1", name="Agent", role="agent", input={}, seq=1)

    assert await sse_utils.try_acquire_sse_slot() is True
    response = sse_utils.create_sse_response(event_generator())

    chunks = [chunk async for chunk in response.body_iterator]

    assert chunks[0] == "retry: 5000\n\n"
    assert chunks[1].startswith("id: 1\ndata: ")
    assert semaphore.locked() is False


@pytest.mark.asyncio
async def test_create_sse_response_emits_explicit_id_for_dict_payload(monkeypatch):
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)

    async def event_generator():
        yield {"event_id": "conversation:conv_1:seq:7", "type": "conversation_update", "seq": 7}

    assert await sse_utils.try_acquire_sse_slot() is True
    response = sse_utils.create_sse_response(event_generator())

    chunks = [chunk async for chunk in response.body_iterator]

    assert chunks[1].startswith("id: conversation:conv_1:seq:7\ndata: ")


@pytest.mark.asyncio
async def test_create_sse_response_emits_heartbeat_while_generator_is_silent(monkeypatch):
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)

    ready = asyncio.Event()

    async def event_generator():
        await ready.wait()
        yield {"type": "done"}

    assert await sse_utils.try_acquire_sse_slot() is True
    response = sse_utils.create_sse_response(
        event_generator(),
        heartbeat_interval=0.01,
        connection_timeout=1,
        cancel_on_disconnect=False,
    )

    iterator = response.body_iterator
    assert await anext(iterator) == "retry: 5000\n\n"
    assert await asyncio.wait_for(anext(iterator), timeout=0.2) == ": heartbeat\n\n"
    await iterator.aclose()


@pytest.mark.asyncio
async def test_create_sse_response_error_seq_follows_last_event_seq(monkeypatch):
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)

    async def event_generator():
        yield Event.start(call_id="root_call", name="Agent", role="agent", input={}, seq=2048)
        raise RuntimeError("stream failed")

    assert await sse_utils.try_acquire_sse_slot() is True
    response = sse_utils.create_sse_response(event_generator(), cancel_on_disconnect=False)

    chunks = [chunk async for chunk in response.body_iterator]

    error_payload = json.loads(chunks[2].split("data: ", 1)[1])
    assert chunks[1].startswith("id: 2048\ndata: ")
    assert chunks[2].startswith("id: 2049\ndata: ")
    assert error_payload["seq"] == 2049
    assert error_payload["root_call_id"] == "root_call"
