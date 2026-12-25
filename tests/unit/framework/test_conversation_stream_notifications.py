from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import Any

import pytest

from agentflow_core.database import conversation_stream_notifications as notifications


@pytest.fixture(autouse=True)
def no_shared_redis(monkeypatch: pytest.MonkeyPatch):
    # Wake states are per event loop, so each async test starts with none.
    monkeypatch.setattr(notifications, "get_shared_redis", _no_redis)
    monkeypatch.setattr(notifications, "get_blocking_redis", _no_redis)


async def _no_redis():
    return None


class _FakePubSub:
    def __init__(self, redis: _FakeRedis) -> None:
        self.redis = redis
        self.channel: str | None = None
        self.closed = False

    async def subscribe(self, channel: str) -> None:
        self.channel = channel

    async def get_message(self, *, ignore_subscribe_messages: bool, timeout: float) -> dict[str, Any] | None:
        _ = ignore_subscribe_messages
        if self.channel is None:
            return None
        try:
            return await asyncio.wait_for(self.redis.messages[self.channel].get(), timeout=timeout)
        except asyncio.TimeoutError:
            return None

    async def unsubscribe(self, channel: str) -> None:
        if self.channel == channel:
            self.channel = None

    async def aclose(self) -> None:
        self.closed = True


class _FakeScript:
    """Stand-in for ``redis.asyncio``'s registered ``Script`` object.

    The real one hashes the body once at registration and then dispatches
    EVALSHA, falling back to EVAL only after a NOSCRIPT. Recording ``evalsha``
    here is what pins that the script body stops travelling on every wake.
    """

    def __init__(self, redis: _FakeRedis, script: str) -> None:
        assert "INCR" in script and "EXPIRE" in script and "PUBLISH" in script
        self.redis = redis
        self.script = script

    async def __call__(self, *, keys: list[str], args: list[Any]) -> int:
        self.redis.round_trips.append("evalsha")
        assert len(keys) == 2, f"wake script expects 2 keys, got {len(keys)}"
        counter_key, channel = keys[0], keys[1]
        ttl = int(args[0])
        self.redis.values[counter_key] = self.redis.values.get(counter_key, 0) + 1
        generation = self.redis.values[counter_key]
        self.redis.expirations[counter_key] = ttl
        await self.redis.messages[channel].put({"channel": channel, "data": str(generation)})
        return generation


class _FakeRedis:
    """Fake Redis that only speaks the commands the wake path actually uses.

    The wake is one registered script: three awaited commands cost three round
    trips per notification, roughly 25 per streamed response. ``incr`` /
    ``expire`` / ``publish`` are deliberately absent so a regression back to
    them fails here rather than passing quietly at three times the latency, and
    ``eval`` is absent so a regression back to shipping the script body on every
    wake fails here too.
    """

    def __init__(self) -> None:
        self.values: dict[str, int] = {}
        self.messages: defaultdict[str, asyncio.Queue[dict[str, Any]]] = defaultdict(asyncio.Queue)
        self.pubsubs: list[_FakePubSub] = []
        self.round_trips: list[str] = []
        self.expirations: dict[str, int] = {}

    async def get(self, key: str) -> int:
        self.round_trips.append("get")
        return self.values.get(key, 0)

    def register_script(self, script: str) -> _FakeScript:
        return _FakeScript(self, script)

    def pubsub(self) -> _FakePubSub:
        pubsub = _FakePubSub(self)
        self.pubsubs.append(pubsub)
        return pubsub


async def test_conversation_stream_notification_wakes_local_waiter() -> None:
    cursor = await notifications.capture_conversation_stream_wake_cursor("conv_notify", tenant_id="tenant_a")
    wait_task = asyncio.create_task(
        notifications.wait_for_conversation_stream_change(cursor, timeout_seconds=1),
    )

    await asyncio.sleep(0)
    await notifications.notify_conversation_stream_changed("conv_notify", tenant_id="tenant_a")

    assert await asyncio.wait_for(wait_task, timeout=0.5) is True


async def test_conversation_stream_notification_wait_times_out_without_change() -> None:
    cursor = await notifications.capture_conversation_stream_wake_cursor("conv_idle", tenant_id="tenant_a")

    with pytest.raises(asyncio.TimeoutError):
        await notifications.wait_for_conversation_stream_change(cursor, timeout_seconds=0.01)


async def test_conversation_stream_notification_cursor_prevents_local_race() -> None:
    cursor = await notifications.capture_conversation_stream_wake_cursor("conv_race", tenant_id="tenant_a")

    await notifications.notify_conversation_stream_changed("conv_race", tenant_id="tenant_a")

    assert await notifications.wait_for_conversation_stream_change(cursor, timeout_seconds=1) is True


async def test_conversation_stream_notification_uses_explicit_tenant_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = _FakeRedis()

    async def _redis() -> _FakeRedis:
        return redis

    monkeypatch.setattr(notifications, "get_shared_redis", _redis)
    monkeypatch.setattr(notifications, "get_blocking_redis", _redis)

    cursor = await notifications.capture_conversation_stream_wake_cursor("conv_tenant", tenant_id="tenant_a")

    await notifications.notify_conversation_stream_changed("conv_tenant", tenant_id="tenant_b")
    with pytest.raises(asyncio.TimeoutError):
        await notifications.wait_for_conversation_stream_change(cursor, timeout_seconds=0.01)

    wait_task = asyncio.create_task(notifications.wait_for_conversation_stream_change(cursor, timeout_seconds=1))
    await asyncio.sleep(0)
    await notifications.notify_conversation_stream_changed("conv_tenant", tenant_id="tenant_a")

    assert await asyncio.wait_for(wait_task, timeout=0.5) is True
    assert all(pubsub.closed for pubsub in redis.pubsubs)


async def test_conversation_stream_notification_is_one_redis_round_trip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bump, TTL refresh, and publish must travel as a single Redis call.

    They were three sequential awaits, and the notification is issued roughly
    25 times per streamed response, so the wake alone cost ~75 round trips per
    response. The generation PUBLISH carries still has to be the one INCR
    returned, and the TTL still has to be refreshed.

    That single call must be an EVALSHA dispatched through a registered
    script, not an EVAL: the wake fires often enough that re-uploading the
    script body every time is pure wasted bandwidth.
    """
    redis = _FakeRedis()

    async def _redis() -> _FakeRedis:
        return redis

    monkeypatch.setattr(notifications, "get_shared_redis", _redis)
    monkeypatch.setattr(notifications, "get_blocking_redis", _redis)

    await notifications.notify_conversation_stream_changed("conv_single_trip", tenant_id="tenant_a")

    assert redis.round_trips == ["evalsha"]

    key = notifications._wake_key("conv_single_trip", tenant_id="tenant_a")
    assert redis.values[notifications._redis_counter_key(key)] == 1
    assert redis.expirations[notifications._redis_counter_key(key)] == notifications._REDIS_WAKE_TTL_SECONDS
    published = await asyncio.wait_for(redis.messages[notifications._redis_channel(key)].get(), timeout=0.5)
    assert published["data"] == "1"

    await notifications.notify_conversation_stream_changed("conv_single_trip", tenant_id="tenant_a")
    assert redis.round_trips == ["evalsha", "evalsha"]
    published = await asyncio.wait_for(redis.messages[notifications._redis_channel(key)].get(), timeout=0.5)
    assert published["data"] == "2"
