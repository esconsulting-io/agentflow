"""Process-wide async Redis clients built lazily from ``REDIS_URL``.

``get_shared_redis`` returns one cached ``redis.asyncio`` client per event loop for ordinary commands, or None when
``REDIS_URL`` is unset or invalid. ``get_blocking_redis`` returns a second client, on its own pool, for commands that
wait server-side (BLPOP, XREAD BLOCK, pub/sub waits): a wait holds its connection for the whole wait, so it must
neither starve the shared pool nor trip the shared socket timeout.

``build_redis_client`` is the only place a Redis client or pool is constructed (rule CONN-2/redis-client). Every
client it builds has a bounded ``BlockingConnectionPool`` and socket, connect and health-check timeouts.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
from dataclasses import dataclass
import inspect
from typing import Any

import redis.asyncio as aioredis

from agentflow_core.config.settings import settings
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import exception_log_data
from agentflow_core.utils.async_tasks import fire_and_forget

logger = get_logger()

# The longest server-side wait any caller of ``get_blocking_redis`` may request (BLPOP/XREAD ``timeout``/``block``).
# The blocking client's read timeout is this plus REDIS_SOCKET_TIMEOUT_MS, so a legitimate wait never times out
# client-side while a dead connection still fails.
BLOCKING_COMMAND_MAX_SECONDS = 30.0


@dataclass(frozen=True)
class RedisClientLimits:
    """Connection bounds and timeouts for one Redis client; all values are seconds except ``max_connections``."""

    max_connections: int
    pool_timeout: float
    socket_timeout: float
    socket_connect_timeout: float
    health_check_interval: float

    def __post_init__(self) -> None:
        if self.max_connections <= 0:
            raise ValueError("Redis max_connections must be positive")
        if min(self.pool_timeout, self.socket_timeout, self.socket_connect_timeout) <= 0:
            raise ValueError("Redis pool, socket and connect timeouts must be positive")
        if self.health_check_interval < 0:
            raise ValueError("Redis health_check_interval must not be negative")


def shared_client_limits() -> RedisClientLimits:
    """Limits for the shared client, from Settings."""
    return RedisClientLimits(
        max_connections=settings.REDIS_MAX_CONNECTIONS,
        pool_timeout=settings.REDIS_POOL_TIMEOUT_MS / 1000,
        socket_timeout=settings.REDIS_SOCKET_TIMEOUT_MS / 1000,
        socket_connect_timeout=settings.REDIS_SOCKET_CONNECT_TIMEOUT_MS / 1000,
        health_check_interval=settings.REDIS_HEALTH_CHECK_INTERVAL_SECONDS,
    )


def blocking_client_limits() -> RedisClientLimits:
    """Limits for the blocking-command client: its read timeout outlasts the longest allowed server-side wait."""
    return RedisClientLimits(
        max_connections=settings.REDIS_BLOCKING_MAX_CONNECTIONS,
        pool_timeout=settings.REDIS_POOL_TIMEOUT_MS / 1000,
        socket_timeout=BLOCKING_COMMAND_MAX_SECONDS + settings.REDIS_SOCKET_TIMEOUT_MS / 1000,
        socket_connect_timeout=settings.REDIS_SOCKET_CONNECT_TIMEOUT_MS / 1000,
        health_check_interval=settings.REDIS_HEALTH_CHECK_INTERVAL_SECONDS,
    )


def build_redis_client(url: str, limits: RedisClientLimits) -> aioredis.Redis:
    """Build a ``decode_responses`` client over a bounded pool; closing the client closes its pool."""
    if not url:
        raise ValueError("Redis URL is required")
    try:
        pool = aioredis.BlockingConnectionPool.from_url(
            url,
            max_connections=limits.max_connections,
            timeout=limits.pool_timeout,
            socket_timeout=limits.socket_timeout,
            socket_connect_timeout=limits.socket_connect_timeout,
            health_check_interval=limits.health_check_interval,
            decode_responses=True,
        )
    except ValueError:
        # An unescaped "/" or "#" in the password ends the host early, and the port error then prints the password.
        raise ValueError(
            "REDIS_URL is not a valid Redis URL: use redis://, rediss:// or unix://, and percent-encode any special "
            "characters in its user name and password"
        ) from None
    return aioredis.Redis.from_pool(pool)


def redis_key_segment(value: str) -> str:
    """Normalise a non-empty value into a safe ``agentflow:{segment}:`` key namespace segment."""
    normalized = value.strip().lower() if value else ""
    if not normalized:
        raise ValueError("Redis key segment requires a non-empty value")
    return "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in normalized)


async def close_redis_client(client: Any) -> None:
    close = getattr(client, "aclose", None) or getattr(client, "close", None)
    if close is None:
        return
    with contextlib.suppress(Exception):
        result = close()
        if inspect.isawaitable(result):
            await result


def _close_redis_client_sync(client: Any) -> None:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(close_redis_client(client))
        return
    fire_and_forget(close_redis_client(client), description="close stale redis client")


class _LoopRedis:
    """The client one event loop uses; ``client`` is None when Redis is not configured."""

    __slots__ = ("client",)

    def __init__(self, client: Any | None) -> None:
        self.client = client


class SharedRedis:
    """One ``redis.asyncio`` client per event loop.

    ``redis.asyncio`` clients are event-loop-bound: TestClient and other embedded ASGI runners create several loops
    in one process, and reusing another loop's client makes lock releases fail and leaves Redis keys stuck until TTL.
    Each loop gets its own client. When a loop first asks, the clients of loops that have since closed are closed
    and dropped, so a process that runs loops one after another holds one client at a time.
    """

    __slots__ = ("_build", "_by_loop")

    def __init__(self, build: Callable[[], Any | None] | None = None) -> None:
        # Builds one loop's client, or None when Redis is unavailable; defaults to the ``REDIS_URL`` client.
        self._build = build
        # Strong keys: a closed loop stays here until the next lookup closes its client.
        self._by_loop: dict[asyncio.AbstractEventLoop, _LoopRedis] = {}

    def __len__(self) -> int:
        """How many event loops hold an entry (tests)."""
        return len(self._by_loop)

    def _add(self, loop: asyncio.AbstractEventLoop) -> tuple[_LoopRedis, list[Any]]:
        """Build ``loop``'s entry and drop closed loops' entries, returning their clients to close."""
        stale = [other for other in list(self._by_loop) if other.is_closed()]
        entry = _LoopRedis((self._build or _build_client)())
        self._by_loop[loop] = entry
        dropped = [self._by_loop.pop(other, None) for other in stale]
        return entry, [old.client for old in dropped if old is not None and old.client is not None]

    async def get(self) -> Any | None:
        loop = asyncio.get_running_loop()
        entry = self._by_loop.get(loop)
        if entry is not None:
            return entry.client
        entry, stale_clients = self._add(loop)
        for client in stale_clients:
            await close_redis_client(client)
        return entry.client

    def get_nowait(self) -> Any | None:
        """``get`` for synchronous callers inside a running loop; closed loops' clients close in the background."""
        loop = asyncio.get_running_loop()
        entry = self._by_loop.get(loop)
        if entry is not None:
            return entry.client
        entry, stale_clients = self._add(loop)
        for client in stale_clients:
            _close_redis_client_sync(client)
        return entry.client

    async def close(self) -> None:
        """Close and drop the running loop's client."""
        entry = self._by_loop.pop(asyncio.get_running_loop(), None)
        if entry is not None and entry.client is not None:
            await close_redis_client(entry.client)

    def reset(self) -> None:
        """Drop every loop's client so the next call rebuilds it, closing the dropped clients."""
        entries = list(self._by_loop.values())
        self._by_loop.clear()
        for entry in entries:
            if entry.client is not None:
                _close_redis_client_sync(entry.client)


def _build_from_settings(name: str, limits: Callable[[], RedisClientLimits]) -> Any | None:
    redis_url = settings.REDIS_URL
    if not redis_url:
        return None
    try:
        client = build_redis_client(redis_url, limits())
    except ValueError as e:
        logger.warning(
            f"REDIS_URL is invalid, {name} Redis client disabled",
            event="redis.url_invalid",
            data=exception_log_data(e),
        )
        return None
    logger.info(f"Redis {name} client configured ({redis_url.split('@')[-1]})")
    return client


def _build_client() -> Any | None:
    return _build_from_settings("shared", shared_client_limits)


def _build_blocking_client() -> Any | None:
    return _build_from_settings("blocking", blocking_client_limits)


shared_redis = SharedRedis()
# Server-side waits (BLPOP, XREAD BLOCK, pub/sub) hold a connection for the whole wait, so they get their own pool.
blocking_redis = SharedRedis(build=_build_blocking_client)


async def get_shared_redis() -> Any | None:
    """Return the running loop's shared async Redis client, or None when unavailable."""
    return await shared_redis.get()


async def get_blocking_redis() -> Any | None:
    """Return the running loop's client for server-side waits up to ``BLOCKING_COMMAND_MAX_SECONDS``, or None."""
    return await blocking_redis.get()


async def close_shared_redis() -> None:
    """Close and drop the running loop's cached Redis clients."""
    await shared_redis.close()
    await blocking_redis.close()


def reset_shared_redis() -> None:
    """Drop the cached clients so the next call rebuilds them.

    ``redis.asyncio`` binds its connection pool to the event loop that
    first uses it. The test suite runs each async test on a fresh event
    loop; resetting per test forces a rebuild on the current loop and
    closes the clients of earlier loops.
    """
    shared_redis.reset()
    blocking_redis.reset()
