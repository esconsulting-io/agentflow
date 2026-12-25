"""Unit tests for SSE slot acquisition helpers."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
import contextvars
import json
from typing import Any
from unittest.mock import Mock

import pytest
from starlette.responses import StreamingResponse

from agentflow_core.app.endpoints.sse_event_shapes import conversation_stream_event
from agentflow_core.context.tool_context import clear_context
from agentflow_core.execution.trace_phases import TracePhase
from agentflow_core.models.executable import Event, EventType, ExecutionContext
from agentflow_core.observability import metrics
from agentflow_core.streaming import capacity, event_json, response as sse_response
from agentflow_core.utils import serialization
from tests.fixtures.principals import canonical_test_user_id
from tests.fixtures.sse_capacity import install_sse_capacity


def test_stream_error_retains_known_provider_rate_limit_classification():
    from litellm.exceptions import RateLimitError

    event = event_json.create_error_event(
        RateLimitError(message="Rate limit reached", llm_provider="openai", model="test-model"),
        call_id="rate_limited_root",
    )

    assert event["content"]["code"] == event["content"]["error_category"] == "provider_rate_limit"
    assert event["content"]["message"] == event["content"]["error_message"]
    assert event["content"]["retryable"] is True
    assert event["content"]["provider"] == "openai"
    assert event["content"]["request_id"] == "rate_limited_root"


@pytest.mark.parametrize("delimiter", ["\n", "\r", "\x00"])
async def test_named_sse_rejects_event_type_delimiters(delimiter):
    async def source():
        yield {"type": f"header{delimiter}event: injected", "content": "must not be sent"}

    response = sse_response.create_sse_response(source(), cancel_on_disconnect=False, named_events=True)
    frames = [frame async for frame in response.body_iterator]
    assert len(frames) == 2
    assert frames[1].startswith("event: error\n")
    payload = json.loads(frames[1].split("data: ", 1)[1])
    assert payload["type"] == "error"
    assert payload["content"]["code"] == "internal_error"
    assert "event: injected" not in frames[1]


@pytest.fixture(autouse=True)
def reset_sse_slot_context():
    clear_context()
    yield
    clear_context()


class _FakeRedis:
    def __init__(self):
        self.zsets: dict[str, dict[str, float]] = {}
        self.expirations: dict[str, int] = {}
        self.raise_on_expire = False
        self.raise_on_zrem = False

    def register_script(self, _script: str) -> Callable[..., Awaitable[list[int]]]:
        """Emulate ``_DISTRIBUTED_SSE_ACQUIRE_ALL_SCRIPT``: ``[1]`` or ``[0, key_index, count]``."""

        async def _acquire_all(*, keys: list[str], args: list[Any]) -> list[int]:
            now, stale_before, ttl = args[0], args[1], args[2]
            acquired: list[tuple[str, str]] = []
            for index, key in enumerate(keys):
                limit, lease_id = args[3 + index * 2], args[4 + index * 2]
                zset = self.zsets.setdefault(key, {})
                for member, score in list(zset.items()):
                    if score <= stale_before:
                        zset.pop(member, None)
                count = len(zset)
                if count >= limit:
                    for acquired_key, acquired_lease_id in acquired:
                        self.zsets[acquired_key].pop(acquired_lease_id, None)
                        if self.zsets[acquired_key]:
                            await self.expire(acquired_key, ttl)
                        else:
                            await self.delete(acquired_key)
                    if count == 0:
                        await self.delete(key)
                    else:
                        await self.expire(key, ttl)
                    return [0, index + 1, count]
                zset[lease_id] = now
                await self.expire(key, ttl)
                acquired.append((key, lease_id))
            return [1]

        return _acquire_all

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
    install_sse_capacity(monkeypatch, semaphore=semaphore)

    lease = await capacity.try_acquire_sse_slot()

    assert isinstance(lease, capacity.SseSlotLease)
    assert lease.semaphore is semaphore
    assert semaphore.locked() is True
    lease.release()


@pytest.mark.asyncio
async def test_try_acquire_sse_slot_respects_distributed_capacity(monkeypatch):
    redis = _FakeRedis()
    semaphore = asyncio.Semaphore(2)
    install_sse_capacity(monkeypatch, semaphore=semaphore, fleet=1)

    async def _get_shared_redis():
        return redis

    monkeypatch.setattr(capacity, "get_shared_redis", _get_shared_redis)

    lease = await capacity.try_acquire_sse_slot()
    assert isinstance(lease, capacity.SseSlotLease)
    assert await capacity.try_acquire_sse_slot() is None
    assert await redis.zcard(capacity.DISTRIBUTED_SSE_SLOT_KEY) == 1

    lease.release()
    await asyncio.sleep(0)

    assert capacity.DISTRIBUTED_SSE_SLOT_KEY not in redis.zsets
    next_lease = await capacity.try_acquire_sse_slot()
    assert isinstance(next_lease, capacity.SseSlotLease)
    next_lease.release()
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
    install_sse_capacity(monkeypatch, semaphore=semaphore, fleet=5, per_tenant=5, per_user=5)
    # Deliberately NOT calling ```` — the regression
    # this test pins is exactly that the contextvars aren't populated
    # at the SSE-acquire moment.

    async def _get_shared_redis():
        return redis

    monkeypatch.setattr(capacity, "get_shared_redis", _get_shared_redis)

    lease = await capacity.try_acquire_sse_slot(
        tenant_id="tenant-a",
        user_id=canonical_test_user_id("auth0|owner"),
    )
    assert isinstance(lease, capacity.SseSlotLease)

    expected_keys = {
        capacity.DISTRIBUTED_SSE_SLOT_KEY,
        f"{capacity.DISTRIBUTED_SSE_SLOT_KEY}:tenant:tenant-a",
        f"{capacity.DISTRIBUTED_SSE_SLOT_KEY}:tenant:tenant-a:user:{canonical_test_user_id('auth0|owner')}",
    }
    assert set(redis.zsets) == expected_keys

    lease.release()
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_sse_lease_releases_all_scoped_distributed_tokens(monkeypatch):
    redis = _FakeRedis()
    semaphore = asyncio.Semaphore(1)
    install_sse_capacity(monkeypatch, semaphore=semaphore, fleet=5, per_tenant=5, per_user=5)

    async def _get_shared_redis():
        return redis

    monkeypatch.setattr(capacity, "get_shared_redis", _get_shared_redis)

    lease = await capacity.try_acquire_sse_slot(tenant_id="tenant-a", user_id=canonical_test_user_id("auth0|owner"))
    assert isinstance(lease, capacity.SseSlotLease)
    expected_keys = {
        capacity.DISTRIBUTED_SSE_SLOT_KEY,
        f"{capacity.DISTRIBUTED_SSE_SLOT_KEY}:tenant:tenant-a",
        f"{capacity.DISTRIBUTED_SSE_SLOT_KEY}:tenant:tenant-a:user:{canonical_test_user_id('auth0|owner')}",
    }
    assert set(redis.zsets) == expected_keys
    active_counts = [await redis.zcard(key) for key in expected_keys]
    assert active_counts == [1, 1, 1]

    lease.release()
    await asyncio.sleep(0)

    assert not any(redis.zsets.get(key) for key in expected_keys)


@pytest.mark.asyncio
async def test_try_acquire_sse_slot_rolls_back_distributed_count_after_post_incr_failure(monkeypatch):
    redis = _FakeRedis()
    redis.raise_on_expire = True
    semaphore = asyncio.Semaphore(1)
    install_sse_capacity(monkeypatch, semaphore=semaphore)

    async def _get_shared_redis():
        return redis

    monkeypatch.setattr(capacity, "get_shared_redis", _get_shared_redis)

    lease = await capacity.try_acquire_sse_slot()
    assert isinstance(lease, capacity.SseSlotLease)
    assert capacity.DISTRIBUTED_SSE_SLOT_KEY not in redis.zsets

    lease.release()


@pytest.mark.asyncio
async def test_sse_leases_released_out_of_order_remove_only_their_redis_tokens(monkeypatch):
    redis = _FakeRedis()
    semaphore = asyncio.Semaphore(2)
    install_sse_capacity(monkeypatch, semaphore=semaphore, fleet=2, per_tenant=2, per_user=2)

    async def _get_shared_redis():
        return redis

    monkeypatch.setattr(capacity, "get_shared_redis", _get_shared_redis)

    first_lease = await capacity.try_acquire_sse_slot(tenant_id="tenant-a", user_id="user-a")
    second_lease = await capacity.try_acquire_sse_slot(tenant_id="tenant-a", user_id="user-a")
    assert isinstance(first_lease, capacity.SseSlotLease)
    assert isinstance(second_lease, capacity.SseSlotLease)
    first_tokens = dict(first_lease.distributed_tokens)
    second_tokens = dict(second_lease.distributed_tokens)
    assert first_tokens.keys() == second_tokens.keys()
    for key in first_tokens:
        assert set(redis.zsets[key]) == {first_tokens[key], second_tokens[key]}

    second_lease.release()
    await asyncio.sleep(0)
    for key, first_token in first_tokens.items():
        assert set(redis.zsets[key]) == {first_token}

    first_lease.release()
    await asyncio.sleep(0)
    assert not any(redis.zsets.get(key) for key in first_tokens)


@pytest.mark.asyncio
async def test_sse_lease_double_and_concurrent_release_does_not_over_release_local_capacity():
    semaphore = asyncio.Semaphore(0)
    lease = capacity.SseSlotLease(semaphore=semaphore)

    async def _release_after_yield():
        await asyncio.sleep(0)
        lease.release()

    await asyncio.gather(*(_release_after_yield() for _ in range(20)))

    assert lease.released is True
    assert semaphore._value == 1


@pytest.mark.asyncio
async def test_sse_lease_releases_the_acquired_semaphore_after_global_swap(monkeypatch):
    acquired_semaphore = asyncio.Semaphore(1)
    replacement_semaphore = asyncio.Semaphore(1)
    await replacement_semaphore.acquire()
    install_sse_capacity(monkeypatch, semaphore=acquired_semaphore)
    lease = await capacity.try_acquire_sse_slot()
    assert isinstance(lease, capacity.SseSlotLease)

    install_sse_capacity(monkeypatch, semaphore=replacement_semaphore)
    lease.release()

    assert acquired_semaphore.locked() is False
    assert replacement_semaphore.locked() is True


@pytest.mark.asyncio
async def test_copied_contexts_cannot_change_sse_lease_identity(monkeypatch):
    redis = _FakeRedis()
    semaphore = asyncio.Semaphore(2)
    install_sse_capacity(monkeypatch, semaphore=semaphore, fleet=2)

    async def _get_shared_redis():
        return redis

    monkeypatch.setattr(capacity, "get_shared_redis", _get_shared_redis)
    first_lease = await capacity.try_acquire_sse_slot()
    copied_context = contextvars.copy_context()
    second_lease = await capacity.try_acquire_sse_slot()
    assert isinstance(first_lease, capacity.SseSlotLease)
    assert isinstance(second_lease, capacity.SseSlotLease)

    copied_context.run(second_lease.release)
    await asyncio.sleep(0)

    first_token = first_lease.distributed_tokens[0][1]
    assert set(redis.zsets[capacity.DISTRIBUTED_SSE_SLOT_KEY]) == {first_token}
    first_lease.release()
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_tenant_and_user_distributed_capacity_limits_remain_exact(monkeypatch):
    diagnostic_log = Mock()
    counter = Mock()
    monkeypatch.setattr(capacity.logger, "warning", diagnostic_log)
    monkeypatch.setattr(metrics, "safe_increment", counter)
    redis = _FakeRedis()
    semaphore = asyncio.Semaphore(5)
    install_sse_capacity(monkeypatch, semaphore=semaphore, fleet=5, per_tenant=2, per_user=1)

    async def _get_shared_redis():
        return redis

    monkeypatch.setattr(capacity, "get_shared_redis", _get_shared_redis)
    first_user_lease = await capacity.try_acquire_sse_slot(tenant_id="tenant-a", user_id="user-a")
    assert isinstance(first_user_lease, capacity.SseSlotLease)
    assert await capacity.try_acquire_sse_slot(tenant_id="tenant-a", user_id="user-a") is None

    second_user_lease = await capacity.try_acquire_sse_slot(tenant_id="tenant-a", user_id="user-b")
    assert isinstance(second_user_lease, capacity.SseSlotLease)
    assert await capacity.try_acquire_sse_slot(tenant_id="tenant-a", user_id="user-c") is None

    assert [call.kwargs["data"] for call in diagnostic_log.call_args_list] == [
        {"reason": "user_capacity", "active": 1, "limit": 1, "tenant_id": "tenant-a"},
        {"reason": "tenant_capacity", "active": 2, "limit": 2, "tenant_id": "tenant-a"},
    ]
    assert [call.kwargs for call in counter.call_args_list] == [
        {"tags": ["reason:user_capacity"], "include_tenant": False},
        {"tags": ["reason:tenant_capacity"], "include_tenant": False},
    ]
    other_tenant_lease = await capacity.try_acquire_sse_slot(tenant_id="tenant-b", user_id="user-a")
    assert isinstance(other_tenant_lease, capacity.SseSlotLease)
    for lease in (first_user_lease, second_user_lease, other_tenant_lease):
        lease.release()
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_redis_release_failure_keeps_local_capacity_correct(monkeypatch):
    redis = _FakeRedis()
    semaphore = asyncio.Semaphore(1)
    install_sse_capacity(monkeypatch, semaphore=semaphore)

    async def _get_shared_redis():
        return redis

    monkeypatch.setattr(capacity, "get_shared_redis", _get_shared_redis)
    lease = await capacity.try_acquire_sse_slot()
    assert isinstance(lease, capacity.SseSlotLease)
    redis.raise_on_zrem = True

    lease.release()
    await asyncio.sleep(0)

    assert semaphore.locked() is False
    assert await redis.zcard(capacity.DISTRIBUTED_SSE_SLOT_KEY) == 1


@pytest.mark.asyncio
async def test_try_acquire_sse_slot_uses_local_capacity_when_distributed_rollback_fails(monkeypatch):
    redis = _FakeRedis()
    redis.raise_on_expire = True
    redis.raise_on_zrem = True
    semaphore = asyncio.Semaphore(1)
    install_sse_capacity(monkeypatch, semaphore=semaphore)

    async def _get_shared_redis():
        return redis

    monkeypatch.setattr(capacity, "get_shared_redis", _get_shared_redis)

    lease = await capacity.try_acquire_sse_slot()
    assert isinstance(lease, capacity.SseSlotLease)
    assert semaphore.locked() is True
    lease.release()


@pytest.mark.asyncio
async def test_try_acquire_sse_slot_uses_local_capacity_when_distributed_capacity_check_fails(monkeypatch):
    redis = _FakeRedis()
    redis.raise_on_expire = True
    semaphore = asyncio.Semaphore(1)
    install_sse_capacity(monkeypatch, semaphore=semaphore, fleet=1)
    redis.zsets[capacity.DISTRIBUTED_SSE_SLOT_KEY] = {"existing": capacity.time.time()}

    async def _get_shared_redis():
        return redis

    monkeypatch.setattr(capacity, "get_shared_redis", _get_shared_redis)

    lease = await capacity.try_acquire_sse_slot()
    assert isinstance(lease, capacity.SseSlotLease)
    assert await redis.zcard(capacity.DISTRIBUTED_SSE_SLOT_KEY) == 1
    assert semaphore.locked() is True
    lease.release()


@pytest.mark.asyncio
async def test_try_acquire_sse_slot_releases_local_slot_on_cancelled_distributed_acquire(monkeypatch):
    semaphore = asyncio.Semaphore(1)
    install_sse_capacity(monkeypatch, semaphore=semaphore)

    class _CancelledAdmissionRedis(_FakeRedis):
        def register_script(self, _script: str) -> Callable[..., Awaitable[list[int]]]:
            async def _cancelled(**_kwargs: Any) -> list[int]:
                raise asyncio.CancelledError()

            return _cancelled

    async def _get_shared_redis():
        return _CancelledAdmissionRedis()

    monkeypatch.setattr(capacity, "get_shared_redis", _get_shared_redis)

    with pytest.raises(asyncio.CancelledError):
        await capacity.try_acquire_sse_slot()

    assert semaphore.locked() is False


@pytest.mark.asyncio
async def test_try_acquire_sse_slot_removes_stale_distributed_leases(monkeypatch):
    redis = _FakeRedis()
    semaphore = asyncio.Semaphore(1)
    install_sse_capacity(monkeypatch, semaphore=semaphore, fleet=1)
    redis.zsets[capacity.DISTRIBUTED_SSE_SLOT_KEY] = {
        "stale": capacity.time.time() - capacity._DISTRIBUTED_SSE_SLOT_TTL_SECONDS - 1
    }

    async def _get_shared_redis():
        return redis

    monkeypatch.setattr(capacity, "get_shared_redis", _get_shared_redis)

    lease = await capacity.try_acquire_sse_slot()
    assert isinstance(lease, capacity.SseSlotLease)
    assert "stale" not in redis.zsets[capacity.DISTRIBUTED_SSE_SLOT_KEY]
    assert await redis.zcard(capacity.DISTRIBUTED_SSE_SLOT_KEY) == 1

    lease.release()
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_try_acquire_sse_slot_returns_none_when_at_capacity(monkeypatch):
    diagnostic_log = Mock()
    monkeypatch.setattr(capacity.logger, "warning", diagnostic_log)
    semaphore = asyncio.Semaphore(1)
    await semaphore.acquire()  # exhaust available capacity
    install_sse_capacity(monkeypatch, semaphore=semaphore)

    acquired = await asyncio.wait_for(capacity.try_acquire_sse_slot(), timeout=0.05)

    assert acquired is None
    assert semaphore.locked() is True
    assert diagnostic_log.call_args.kwargs["data"]["reason"] == "local_capacity"


@pytest.mark.asyncio
async def test_try_acquire_sse_slot_uses_non_zero_timeout_with_wait_for(monkeypatch):
    semaphore = asyncio.Semaphore(1)
    install_sse_capacity(monkeypatch, semaphore=semaphore)

    original_wait_for = capacity.asyncio.wait_for

    async def _guarded_wait_for(awaitable, timeout):
        # Simulate Python 3.14 zero-timeout behavior: timeout=0.0 can fail
        # even when semaphore capacity is available.
        if timeout == 0.0:
            raise asyncio.TimeoutError()
        return await original_wait_for(awaitable, timeout=timeout)

    monkeypatch.setattr(capacity.asyncio, "wait_for", _guarded_wait_for)

    lease = await capacity.try_acquire_sse_slot()

    assert isinstance(lease, capacity.SseSlotLease)
    lease.release()


@pytest.mark.asyncio
async def test_sse_slot_lease_release_allows_next_acquire(monkeypatch):
    semaphore = asyncio.Semaphore(1)
    install_sse_capacity(monkeypatch, semaphore=semaphore)

    lease = await capacity.try_acquire_sse_slot()
    assert isinstance(lease, capacity.SseSlotLease)
    assert await capacity.try_acquire_sse_slot() is None

    lease.release()

    next_lease = await capacity.try_acquire_sse_slot()
    assert isinstance(next_lease, capacity.SseSlotLease)
    next_lease.release()


def test_create_sse_response_releases_lease_when_response_construction_fails(monkeypatch):
    semaphore = asyncio.Semaphore(0)
    lease = capacity.SseSlotLease(semaphore=semaphore)

    async def event_generator():
        yield {"type": "never"}

    # Fail inside Starlette's response constructor, the step after the stream is built and before ASGI owns it.
    monkeypatch.setattr(StreamingResponse, "__init__", Mock(side_effect=RuntimeError("response construction failed")))

    with pytest.raises(RuntimeError, match="response construction failed"):
        sse_response.create_sse_response(event_generator(), cancel_on_disconnect=True, sse_lease=lease)

    assert lease.released is True
    assert semaphore._value == 1


@pytest.mark.asyncio
async def test_sse_response_releases_lease_when_asgi_send_fails_before_stream_start():
    semaphore = asyncio.Semaphore(0)
    lease = capacity.SseSlotLease(semaphore=semaphore)

    async def event_generator():
        yield {"type": "never"}

    response = sse_response.create_sse_response(event_generator(), cancel_on_disconnect=True, sse_lease=lease)

    async def receive():
        return {"type": "http.disconnect"}

    async def send(_message):
        raise RuntimeError("ASGI send failed")

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/stream",
        "raw_path": b"/stream",
        "query_string": b"",
        "headers": [],
        "client": ("test", 1),
        "server": ("test", 80),
        "root_path": "",
    }

    with pytest.raises(BaseException, match="ASGI send failed"):
        await response(scope, receive, send)

    assert lease.released is True
    assert semaphore._value == 1


@pytest.mark.asyncio
async def test_create_sse_response_emits_id_for_event_seq(monkeypatch):
    semaphore = asyncio.Semaphore(1)
    install_sse_capacity(monkeypatch, semaphore=semaphore)

    async def event_generator():
        yield Event.start(call_id="call_1", name="Agent", role="agent", input={}, seq=42)

    lease = await capacity.try_acquire_sse_slot()
    assert isinstance(lease, capacity.SseSlotLease)
    response = sse_response.create_sse_response(event_generator(), cancel_on_disconnect=True, sse_lease=lease)

    chunks = [chunk async for chunk in response.body_iterator]

    assert chunks[0] == "retry: 5000\n\n"
    assert chunks[1].startswith("id: 42\ndata: ")


@pytest.mark.asyncio
async def test_create_sse_response_hides_trace_phase_events_by_default(monkeypatch):
    semaphore = asyncio.Semaphore(1)
    install_sse_capacity(monkeypatch, semaphore=semaphore)
    context = ExecutionContext(call_id="call_1", root_call_id="call_1", conversation_id="conv_1")
    phase = TracePhase.start(context, "open_provider_stream", "Prepare/open provider stream")

    async def event_generator():
        yield phase.start_event()
        yield Event.delta(call_id="call_1", root_call_id="call_1", content="visible", seq=context.next_seq())
        yield phase.end_event(context)

    lease = await capacity.try_acquire_sse_slot()
    assert isinstance(lease, capacity.SseSlotLease)
    response = sse_response.create_sse_response(event_generator(), cancel_on_disconnect=True, sse_lease=lease)

    chunks = [chunk async for chunk in response.body_iterator]

    data_chunks = [chunk for chunk in chunks if chunk.startswith("id:")]
    assert len(data_chunks) == 1
    assert '"content":"visible"' in data_chunks[0]
    assert "trace_phase" not in "".join(chunks)


@pytest.mark.asyncio
async def test_create_sse_response_includes_trace_phase_events_when_requested(monkeypatch):
    semaphore = asyncio.Semaphore(1)
    install_sse_capacity(monkeypatch, semaphore=semaphore)
    context = ExecutionContext(call_id="call_1", root_call_id="call_1", conversation_id="conv_1")
    phase = TracePhase.start(context, "open_provider_stream", "Prepare/open provider stream")

    async def event_generator():
        yield phase.start_event()
        yield Event.delta(call_id="call_1", root_call_id="call_1", content="visible", seq=context.next_seq())
        yield phase.end_event(context)

    lease = await capacity.try_acquire_sse_slot()
    assert isinstance(lease, capacity.SseSlotLease)
    response = sse_response.create_sse_response(
        event_generator(),
        cancel_on_disconnect=True,
        include_trace_phases=True,
        sse_lease=lease,
    )

    chunks = [chunk async for chunk in response.body_iterator]

    data_chunks = [chunk for chunk in chunks if chunk.startswith("id:")]
    assert len(data_chunks) == 3
    assert '"trace_phase":true' in "".join(chunks)


@pytest.mark.asyncio
async def test_create_sse_response_releases_slot_when_closed_after_retry_frame(monkeypatch):
    semaphore = asyncio.Semaphore(1)
    install_sse_capacity(monkeypatch, semaphore=semaphore)

    async def event_generator():
        await asyncio.Event().wait()
        yield {"type": "never"}

    lease = await capacity.try_acquire_sse_slot()
    assert isinstance(lease, capacity.SseSlotLease)
    response = sse_response.create_sse_response(
        event_generator(),
        cancel_on_disconnect=False,
        sse_lease=lease,
    )

    iterator = response.body_iterator
    assert await anext(iterator) == "retry: 5000\n\n"
    await iterator.aclose()

    assert semaphore.locked() is False


@pytest.mark.asyncio
async def test_create_sse_response_releases_slot_when_metrics_initialization_fails(monkeypatch):
    from agentflow_core.observability import metrics as metrics_mod

    semaphore = asyncio.Semaphore(1)
    install_sse_capacity(monkeypatch, semaphore=semaphore)

    def _raise_metrics_error():
        raise RuntimeError("metrics unavailable")

    monkeypatch.setattr(metrics_mod.MetricsClient, "get", classmethod(lambda _cls: _raise_metrics_error()))

    async def event_generator():
        yield Event.start(call_id="call_1", name="Agent", role="agent", input={}, seq=1)

    lease = await capacity.try_acquire_sse_slot()
    assert isinstance(lease, capacity.SseSlotLease)
    response = sse_response.create_sse_response(event_generator(), cancel_on_disconnect=True, sse_lease=lease)

    chunks = [chunk async for chunk in response.body_iterator]

    assert chunks[0] == "retry: 5000\n\n"
    assert chunks[1].startswith("id: 1\ndata: ")
    assert semaphore.locked() is False


@pytest.mark.asyncio
async def test_create_sse_response_emits_explicit_id_for_dict_payload(monkeypatch):
    semaphore = asyncio.Semaphore(1)
    install_sse_capacity(monkeypatch, semaphore=semaphore)

    async def event_generator():
        yield {"event_id": "conversation:conv_1:seq:7", "type": "conversation_update", "seq": 7}

    lease = await capacity.try_acquire_sse_slot()
    assert isinstance(lease, capacity.SseSlotLease)
    response = sse_response.create_sse_response(event_generator(), cancel_on_disconnect=True, sse_lease=lease)

    chunks = [chunk async for chunk in response.body_iterator]

    assert chunks[1].startswith("id: conversation:conv_1:seq:7\ndata: ")


@pytest.mark.asyncio
async def test_create_sse_response_emits_heartbeat_while_generator_is_silent(monkeypatch):
    semaphore = asyncio.Semaphore(1)
    install_sse_capacity(monkeypatch, semaphore=semaphore)

    ready = asyncio.Event()

    async def event_generator():
        await ready.wait()
        yield {"type": "done"}

    lease = await capacity.try_acquire_sse_slot()
    assert isinstance(lease, capacity.SseSlotLease)
    response = sse_response.create_sse_response(
        event_generator(),
        heartbeat_interval=0.01,
        connection_timeout=1,
        cancel_on_disconnect=False,
        sse_lease=lease,
    )

    iterator = response.body_iterator
    assert await anext(iterator) == "retry: 5000\n\n"
    assert await asyncio.wait_for(anext(iterator), timeout=0.2) == ": heartbeat\n\n"
    await iterator.aclose()


@pytest.mark.asyncio
async def test_journal_transport_error_preserves_browser_reconnect_cursor():
    async def events():
        yield {"sse_id": "root:7", "root_call_id": "root", "seq": 352}
        raise ConnectionError("journal unavailable")

    response = sse_response.create_sse_response(events(), cancel_on_disconnect=False, journaled=True)
    _, recorded, failure = [frame async for frame in response.body_iterator]
    assert recorded.startswith("id: root:7\n")
    assert failure.startswith("data: ")
    terminal = json.loads(failure.removeprefix("data: "))
    assert (terminal["root_call_id"], terminal["seq"]) == ("root", 353)


@pytest.mark.asyncio
async def test_create_sse_response_error_seq_follows_last_event_seq(monkeypatch):
    semaphore = asyncio.Semaphore(1)
    install_sse_capacity(monkeypatch, semaphore=semaphore)

    async def event_generator():
        yield Event.start(call_id="root_call", name="Agent", role="agent", input={}, seq=2048)
        raise RuntimeError("stream failed")

    lease = await capacity.try_acquire_sse_slot()
    assert isinstance(lease, capacity.SseSlotLease)
    response = sse_response.create_sse_response(
        event_generator(),
        cancel_on_disconnect=False,
        sse_lease=lease,
    )

    chunks = [chunk async for chunk in response.body_iterator]

    error_payload = json.loads(chunks[2].split("data: ", 1)[1])
    assert chunks[1].startswith("id: 2048\ndata: ")
    assert chunks[2].startswith("id: 2049\ndata: ")
    assert error_payload["seq"] == 2049
    assert error_payload["root_call_id"] == "root_call"
    assert error_payload["content"]["request_id"] == "root_call"
    assert error_payload["content"]["error_type"] == "RuntimeError"
    assert error_payload["content"]["error_category"] == "internal_error"
    assert error_payload["content"]["error_message"] == "We couldn't complete your request. Please try again."
    assert "stream failed" not in json.dumps(error_payload)
    assert lease.released is True


@pytest.mark.asyncio
async def test_create_sse_response_timeout_releases_lease(monkeypatch):
    semaphore = asyncio.Semaphore(1)
    install_sse_capacity(monkeypatch, semaphore=semaphore)
    blocked = asyncio.Event()

    async def event_generator():
        await blocked.wait()
        yield {"type": "never"}

    lease = await capacity.try_acquire_sse_slot()
    assert isinstance(lease, capacity.SseSlotLease)
    response = sse_response.create_sse_response(
        event_generator(),
        connection_timeout=0,
        cancel_on_disconnect=False,
        sse_lease=lease,
    )

    chunks = [chunk async for chunk in response.body_iterator]

    assert chunks[0] == "retry: 5000\n\n"
    assert '"error_type":"TimeoutError"' in chunks[1]
    assert lease.released is True


@pytest.mark.asyncio
async def test_shutdown_rejects_new_slots_but_in_flight_response_drains_and_releases(monkeypatch):
    diagnostic_log = Mock()
    monkeypatch.setattr(capacity.logger, "warning", diagnostic_log)
    semaphore = asyncio.Semaphore(1)
    install_sse_capacity(monkeypatch, semaphore=semaphore)

    async def event_generator():
        yield {"type": "done"}

    lease = await capacity.try_acquire_sse_slot()
    assert isinstance(lease, capacity.SseSlotLease)
    response = sse_response.create_sse_response(event_generator(), cancel_on_disconnect=True, sse_lease=lease)
    capacity.mark_sse_shutting_down()

    assert await capacity.try_acquire_sse_slot() is None
    assert diagnostic_log.call_args.kwargs["data"]["reason"] == "shutting_down"
    chunks = [chunk async for chunk in response.body_iterator]

    assert chunks[0] == "retry: 5000\n\n"
    assert lease.released is True
    assert semaphore.locked() is False


@pytest.mark.asyncio
async def test_rejection_telemetry_failure_preserves_admission_and_release(monkeypatch):
    monkeypatch.setattr(capacity.logger, "warning", Mock(side_effect=RuntimeError("logger unavailable")))
    monkeypatch.setattr(metrics, "safe_increment", Mock(side_effect=RuntimeError("metrics unavailable")))
    install_sse_capacity(monkeypatch, semaphore=asyncio.Semaphore(1))
    lease = await capacity.try_acquire_sse_slot()
    assert isinstance(lease, capacity.SseSlotLease)
    assert await capacity.try_acquire_sse_slot() is None
    lease.release()
    next_lease = await capacity.try_acquire_sse_slot()
    assert isinstance(next_lease, capacity.SseSlotLease)
    next_lease.release()


@pytest.mark.asyncio
@pytest.mark.parametrize("event_type", ["conversation_snapshot", "conversation_update"])
async def test_conversation_recovery_preserves_approval_arguments_and_tool_results(event_type):
    arguments = {
        "id": "1234567890123456789",
        "filters": {"accounts": [{"active": False, "limit": 0}]},
        "optional": None,
        "empty_object": {},
        "empty_list": [],
        "user.fields": ["id", "name"],
    }
    message = {
        "id": "assistant_1",
        "role": "assistant",
        "unifiedEvents": [
            {"type": "approval_required", "call_id": "tool_1", "content": {"id": "approval_1", "arguments": arguments}},
            {"type": "end", "call_id": "tool_2", "content": {"result": {"users": [{"id": "123", "name": "Example"}]}}},
        ],
    }
    snapshot = {"conversation": {"id": "conv_1"}, "messages": [message], "markers": [], "is_active": True}
    content = snapshot if event_type == "conversation_snapshot" else {"delta": snapshot}
    event = conversation_stream_event(
        event_type=event_type, conversation_id="conv_1", event_id="cursor_7", seq=7, content=content
    )

    async def events():
        yield event

    lease = capacity.SseSlotLease(semaphore=asyncio.Semaphore(0))
    response = sse_response.create_sse_response(events(), cancel_on_disconnect=True, sse_lease=lease)
    frames = [frame async for frame in response.body_iterator]
    data_lines = [line[6:] for frame in frames for line in frame.splitlines() if line.startswith("data: ")]
    assert len(data_lines) == 1
    assert json.loads(data_lines[0]) == event
    assert frames[1].startswith("id: cursor_7\n")
    assert lease.released is True


@pytest.mark.asyncio
@pytest.mark.parametrize("event_type, key", [(EventType.APPROVAL_REQUIRED, "arguments"), (EventType.END, "result")])
async def test_direct_event_preserves_native_nested_arguments_and_results(event_type, key):
    value = {"leaf": [{"enabled": False, "limit": 0, "id": "1234567890123456789"}]}
    for _ in range(8):
        value = {"nested": value}
    content = {"id": "approval_1", key: value}
    event = Event(type=event_type, call_id="tool_1", content=content, seq=1)

    async def events():
        yield event

    response = sse_response.create_sse_response(
        events(), cancel_on_disconnect=True, sse_lease=capacity.SseSlotLease(semaphore=asyncio.Semaphore(0))
    )
    frames = [frame async for frame in response.body_iterator]
    data_lines = [line[6:] for frame in frames for line in frame.splitlines() if line.startswith("data: ")]
    assert len(data_lines) == 1
    assert json.loads(data_lines[0])["content"] == content


@pytest.mark.asyncio
async def test_sse_frame_retains_bounded_fallback_for_cycles_and_non_json_objects():
    cyclic = {}
    cyclic["self"] = cyclic

    async def values():
        yield "never-consumed"

    generator = values()
    payload = {"cycle": cyclic, "generator": generator}
    try:

        async def events():
            yield payload

        response = sse_response.create_sse_response(
            events(), cancel_on_disconnect=True, sse_lease=capacity.SseSlotLease(semaphore=asyncio.Semaphore(0))
        )
        frames = [frame async for frame in response.body_iterator]
        data_lines = [line[6:] for frame in frames for line in frame.splitlines() if line.startswith("data: ")]
        assert len(data_lines) == 1
        assert json.loads(data_lines[0]) == {
            "cycle": {"self": "<cycle:dict>"},
            "generator": "<async_generator: async_generator>",
            "seq": 0,
        }
    finally:
        await generator.aclose()


def test_native_envelopes_do_not_expand_custom_object_introspection_budget():
    class PrivateObject:
        def __init__(self):
            self.field = "must not be inspected"

    native = {"envelope": {"value": {"nested": {"custom": PrivateObject(), "native": {"preserved": True}}}}}
    assert serialization.safe_json_serialize(native, max_depth=1) == {
        "envelope": {"value": {"nested": {"custom": "<PrivateObject>", "native": {"preserved": True}}}}
    }


@pytest.mark.parametrize("base", [dict, Mapping])
def test_custom_containers_remain_depth_bounded_when_each_child_is_new(base):
    class RecursiveContainer(base):
        def __getitem__(self, key):
            return RecursiveContainer()

        def __iter__(self):
            return iter(["child"])

        def __len__(self):
            return 1

        def items(self):
            return [("child", RecursiveContainer())]

    expected = "<RecursiveContainer>"
    for _ in range(7):
        expected = {"child": expected}
    assert serialization.safe_json_serialize(RecursiveContainer()) == expected


@pytest.mark.parametrize("depth", [128, 129])
def test_native_json_nesting_has_an_explicit_resource_boundary(depth):
    payload = {}
    for _ in range(depth - 1):
        payload = {"child": payload}
    if depth == 128:
        assert serialization.safe_json_serialize(payload) == payload
    else:
        with pytest.raises(ValueError, match="SSE JSON nesting exceeds 128 levels"):
            serialization.safe_json_serialize(payload)


@pytest.mark.asyncio
async def test_excessive_approval_nesting_emits_error_without_partial_arguments_and_releases_slot():
    payload = {}
    for _ in range(129):
        payload = {"child": payload}

    async def events():
        yield Event(
            type=EventType.APPROVAL_REQUIRED,
            call_id="deep-approval",
            content={"id": "approval_1", "tool_name": "provider_search", "arguments": payload},
            seq=1,
        )

    semaphore = asyncio.Semaphore(0)
    response = sse_response.create_sse_response(
        events(), cancel_on_disconnect=True, sse_lease=capacity.SseSlotLease(semaphore=semaphore)
    )
    frames = [frame async for frame in response.body_iterator]
    data = [json.loads(line[6:]) for frame in frames for line in frame.splitlines() if line.startswith("data: ")]
    assert len(data) == 1
    assert data[0]["type"] == "error"
    assert data[0]["call_id"] == "deep-approval"
    assert data[0]["content"]["error_type"] == "ValueError"
    # main publishes the classifier's public wording; the raw ValueError stays in the logged event.
    assert data[0]["content"]["error_message"] == "We couldn't complete your request. Please try again."
    assert not semaphore.locked()
