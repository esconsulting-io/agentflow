from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import Any

import pytest

from framework.utils import conversation_stream_notifications as notifications

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def reset_notifications(monkeypatch: pytest.MonkeyPatch):
    notifications._reset_for_testing()
    monkeypatch.setattr(notifications, "get_shared_redis", _no_redis)
    yield
    notifications._reset_for_testing()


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


class _FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, int] = {}
        self.messages: defaultdict[str, asyncio.Queue[dict[str, Any]]] = defaultdict(asyncio.Queue)
        self.pubsubs: list[_FakePubSub] = []

    async def get(self, key: str) -> int:
        return self.values.get(key, 0)

    async def incr(self, key: str) -> int:
        self.values[key] = self.values.get(key, 0) + 1
        return self.values[key]

    async def expire(self, key: str, ttl: int) -> None:
        _ = key, ttl

    async def publish(self, channel: str, message: str) -> None:
        await self.messages[channel].put({"channel": channel, "data": message})

    def pubsub(self) -> _FakePubSub:
        pubsub = _FakePubSub(self)
        self.pubsubs.append(pubsub)
        return pubsub


@pytest.mark.asyncio
async def test_conversation_stream_notification_wakes_local_waiter() -> None:
    cursor = await notifications.capture_conversation_stream_wake_cursor("conv_notify")
    wait_task = asyncio.create_task(
        notifications.wait_for_conversation_stream_change(cursor, timeout_seconds=1),
    )

    await asyncio.sleep(0)
    await notifications.notify_conversation_stream_changed("conv_notify")

    assert await asyncio.wait_for(wait_task, timeout=0.5) is True


@pytest.mark.asyncio
async def test_conversation_stream_notification_wait_times_out_without_change() -> None:
    cursor = await notifications.capture_conversation_stream_wake_cursor("conv_idle")

    with pytest.raises(asyncio.TimeoutError):
        await notifications.wait_for_conversation_stream_change(cursor, timeout_seconds=0.01)


@pytest.mark.asyncio
async def test_conversation_stream_notification_cursor_prevents_local_race() -> None:
    cursor = await notifications.capture_conversation_stream_wake_cursor("conv_race")

    await notifications.notify_conversation_stream_changed("conv_race")

    assert await notifications.wait_for_conversation_stream_change(cursor, timeout_seconds=1) is True


@pytest.mark.asyncio
async def test_conversation_stream_notification_uses_explicit_tenant_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = _FakeRedis()

    async def _redis() -> _FakeRedis:
        return redis

    monkeypatch.setattr(notifications, "get_shared_redis", _redis)

    cursor = await notifications.capture_conversation_stream_wake_cursor("conv_tenant", tenant_id="tenant_a")

    await notifications.notify_conversation_stream_changed("conv_tenant", tenant_id="tenant_b")
    with pytest.raises(asyncio.TimeoutError):
        await notifications.wait_for_conversation_stream_change(cursor, timeout_seconds=0.01)

    wait_task = asyncio.create_task(notifications.wait_for_conversation_stream_change(cursor, timeout_seconds=1))
    await asyncio.sleep(0)
    await notifications.notify_conversation_stream_changed("conv_tenant", tenant_id="tenant_a")

    assert await asyncio.wait_for(wait_task, timeout=0.5) is True
    assert all(pubsub.closed for pubsub in redis.pubsubs)
