from __future__ import annotations

import asyncio

from framework.utils import redis_pool


def _reset_pool_state() -> None:
    redis_pool.reset_shared_redis()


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
    assert clients[1].closed is True


def test_a_live_loop_keeps_its_client_when_another_loop_asks(monkeypatch):
    import redis.asyncio as aioredis

    from config import settings as config_settings

    class _FakeRedis:
        def __init__(self) -> None:
            self.closed = False

        async def aclose(self) -> None:
            self.closed = True

    clients: list[_FakeRedis] = []

    def _from_url(*args, **kwargs):  # noqa: ARG001
        clients.append(_FakeRedis())
        return clients[-1]

    monkeypatch.setattr(config_settings, "REDIS_URL", "redis://localhost:6379/0", raising=False)
    monkeypatch.setattr(aioredis, "from_url", _from_url)
    _reset_pool_state()

    live = asyncio.new_event_loop()
    try:
        first = live.run_until_complete(redis_pool.get_shared_redis())
        other = asyncio.run(redis_pool.get_shared_redis())
        again = live.run_until_complete(redis_pool.get_shared_redis())

        assert first is again is clients[0]
        assert other is clients[1]
        assert clients[0].closed is False

        live.run_until_complete(redis_pool.close_shared_redis())
        assert clients[0].closed is True
    finally:
        live.close()
        _reset_pool_state()


def test_custom_builder_gives_each_loop_its_own_client_including_sync_callers():
    built: list[object] = []

    class _FakeRedis:
        def __init__(self) -> None:
            self.closed = False

        async def aclose(self) -> None:
            self.closed = True

    def _build():
        built.append(_FakeRedis())
        return built[-1]

    pool = redis_pool.SharedRedis(build=_build)

    async def _sync_then_async():
        first = pool.get_nowait()
        assert pool.get_nowait() is first
        assert await pool.get() is first
        return first

    try:
        first = asyncio.run(_sync_then_async())
        second = asyncio.run(_sync_then_async())
        assert (first, second) == (built[0], built[1])
        assert len(pool) == 1
    finally:
        pool.reset()


def test_a_builder_that_returns_none_is_asked_once_per_loop():
    calls: list[None] = []

    def _unavailable():
        calls.append(None)

    pool = redis_pool.SharedRedis(build=_unavailable)

    async def _ask_twice():
        return pool.get_nowait(), await pool.get()

    assert asyncio.run(_ask_twice()) == (None, None)
    assert len(calls) == 1
