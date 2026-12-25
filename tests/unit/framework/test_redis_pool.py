from __future__ import annotations

import asyncio

import pytest
import redis.asyncio as aioredis

from agentflow_core.artifacts import artifact_view_service
from agentflow_core.config import settings as config_settings
from agentflow_core.streaming import run_event_journal
from agentflow_core.utils import redis_pool


def _reset_pool_state() -> None:
    redis_pool.reset_shared_redis()


def test_shared_redis_client_is_rebuilt_when_event_loop_changes(monkeypatch):
    class _FakeRedis:
        def __init__(self) -> None:
            self.closed = False

        async def aclose(self) -> None:
            self.closed = True

    clients: list[_FakeRedis] = []

    def _build(*args, **kwargs):  # noqa: ARG001
        client = _FakeRedis()
        clients.append(client)
        return client

    monkeypatch.setattr(config_settings.settings, "REDIS_URL", "redis://localhost:6379/0", raising=False)
    monkeypatch.setattr(redis_pool, "build_redis_client", _build)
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
    class _FakeRedis:
        def __init__(self) -> None:
            self.closed = False

        async def aclose(self) -> None:
            self.closed = True

    clients: list[_FakeRedis] = []

    def _build(*args, **kwargs):  # noqa: ARG001
        clients.append(_FakeRedis())
        return clients[-1]

    monkeypatch.setattr(config_settings.settings, "REDIS_URL", "redis://localhost:6379/0", raising=False)
    monkeypatch.setattr(redis_pool, "build_redis_client", _build)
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


def test_factory_bounds_the_pool_and_sets_every_timeout():
    limits = redis_pool.RedisClientLimits(
        max_connections=7, pool_timeout=1.5, socket_timeout=3, socket_connect_timeout=2, health_check_interval=11
    )
    client = redis_pool.build_redis_client("redis://localhost:6379/0", limits)

    pool = client.connection_pool
    assert isinstance(pool, aioredis.BlockingConnectionPool)
    assert pool.max_connections == 7
    assert pool.timeout == 1.5
    assert pool.connection_kwargs["socket_timeout"] == 3
    assert pool.connection_kwargs["socket_connect_timeout"] == 2
    assert pool.connection_kwargs["health_check_interval"] == 11
    assert pool.connection_kwargs["decode_responses"] is True
    assert client.auto_close_connection_pool is True


def test_shared_and_blocking_clients_take_their_bounds_from_settings(monkeypatch):
    monkeypatch.setattr(config_settings.settings, "REDIS_MAX_CONNECTIONS", 9)
    monkeypatch.setattr(config_settings.settings, "REDIS_BLOCKING_MAX_CONNECTIONS", 13)
    monkeypatch.setattr(config_settings.settings, "REDIS_POOL_TIMEOUT_MS", 250)
    monkeypatch.setattr(config_settings.settings, "REDIS_SOCKET_TIMEOUT_MS", 4000)
    monkeypatch.setattr(config_settings.settings, "REDIS_SOCKET_CONNECT_TIMEOUT_MS", 1500)
    monkeypatch.setattr(config_settings.settings, "REDIS_HEALTH_CHECK_INTERVAL_SECONDS", 20)

    shared = redis_pool.shared_client_limits()
    blocking = redis_pool.blocking_client_limits()

    assert shared == redis_pool.RedisClientLimits(
        max_connections=9, pool_timeout=0.25, socket_timeout=4, socket_connect_timeout=1.5, health_check_interval=20
    )
    assert blocking.max_connections == 13
    assert blocking.socket_timeout == redis_pool.BLOCKING_COMMAND_MAX_SECONDS + 4
    assert blocking.socket_connect_timeout == 1.5
    assert blocking.health_check_interval == 20


def test_blocking_waits_fit_inside_the_blocking_client_read_timeout():
    assert artifact_view_service._VIEW_RESPONSE_WAIT_SECONDS <= redis_pool.BLOCKING_COMMAND_MAX_SECONDS
    assert run_event_journal._READ_BLOCK_MS / 1000 <= redis_pool.BLOCKING_COMMAND_MAX_SECONDS


@pytest.mark.parametrize("field", ["max_connections", "pool_timeout", "socket_timeout", "socket_connect_timeout"])
def test_limits_reject_unbounded_values(field):
    values = {
        "max_connections": 1,
        "pool_timeout": 1,
        "socket_timeout": 1,
        "socket_connect_timeout": 1,
        "health_check_interval": 0,
    }
    values[field] = 0
    with pytest.raises(ValueError):
        redis_pool.RedisClientLimits(**values)
