"""Shared async Redis clients built lazily from ``REDIS_URL``.

``get_shared_redis`` returns one cached ``redis.asyncio`` client per event loop,
or None when ``REDIS_URL`` is unset or invalid. ``shared_redis`` owns those
clients. The module also provides ``redis_key_segment`` for key namespaces and
helpers to close clients.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import inspect
from typing import Any

import redis.asyncio as aioredis

from config import settings
from framework.logging.enhanced_logger import get_logger
from framework.utils.async_tasks import fire_and_forget

logger = get_logger()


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


def _build_client() -> Any | None:
    redis_url = settings.REDIS_URL
    if not redis_url:
        return None
    try:
        client = aioredis.from_url(redis_url, decode_responses=True)
    except ValueError as e:
        logger.warning(f"REDIS_URL is invalid, shared Redis client disabled: {e}", event="redis.url_invalid")
        return None
    logger.info(f"Redis client configured ({redis_url.split('@')[-1]})")
    return client


shared_redis = SharedRedis()


async def get_shared_redis() -> Any | None:
    """Return the running loop's shared async Redis client, or None when unavailable."""
    return await shared_redis.get()


async def close_shared_redis() -> None:
    """Close and drop the running loop's cached Redis client."""
    await shared_redis.close()


def reset_shared_redis() -> None:
    """Drop the cached clients so the next call rebuilds them.

    ``redis.asyncio`` binds its connection pool to the event loop that
    first uses it. The test suite runs each async test on a fresh event
    loop; resetting per test forces a rebuild on the current loop and
    closes the clients of earlier loops.
    """
    shared_redis.reset()
