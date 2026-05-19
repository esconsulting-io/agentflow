from __future__ import annotations

import asyncio

import pytest

from framework.utils import redis_pool

pytestmark = pytest.mark.unit


def _reset_pool_state() -> None:
    redis_pool._redis_client = None
    redis_pool._redis_checked = False
    redis_pool._redis_loop = None


def test_shared_redis_client_is_rebuilt_when_event_loop_changes(monkeypatch):
    import redis.asyncio as aioredis

    from config import settings as config_settings

    class _FakeRedis:
        def __init__(self) -> None:
            self.closed = False

        async def aclose(self) -> None:
            self.closed = True

    clients: list[_FakeRedis] = []

    def _from_url(*args, **kwargs):  # noqa: ARG001
        client = _FakeRedis()
        clients.append(client)
        return client

    monkeypatch.setattr(config_settings, "REDIS_URL", "redis://localhost:6379/0", raising=False)
    monkeypatch.setattr(aioredis, "from_url", _from_url)
    _reset_pool_state()

    async def _get_client():
        return await redis_pool.get_shared_redis()

    try:
        first = asyncio.run(_get_client())
        second = asyncio.run(_get_client())
    finally:
        _reset_pool_state()

    assert first is clients[0]
    assert second is clients[1]
    assert clients[0].closed is True
