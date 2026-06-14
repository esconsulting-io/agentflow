"""Shared lazy-initialised async Redis client.

Both request_dedup and sleep_time need the same pattern: try to connect
to REDIS_URL once, cache the result, fall back to None (callers use
in-memory fallback). This module owns the single connection so a fix
or config change applies everywhere.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
from typing import Any

from framework.logging.enhanced_logger import get_logger

logger = get_logger()

_redis_client: Any | None = None
_redis_checked = False
_redis_loop: asyncio.AbstractEventLoop | None = None


def redis_key_segment(value: str | None) -> str:
    """Normalise a value into a safe ``agentflow:{segment}:`` key namespace segment."""
    normalized = str(value or "dev").strip().lower()
    segment = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in normalized)
    return segment or "dev"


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
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(close_redis_client(client))
        return
    running_loop.create_task(close_redis_client(client))


async def get_shared_redis() -> Any | None:
    """Return a shared async Redis client, or None when unavailable."""
    global _redis_client, _redis_checked, _redis_loop
    current_loop = asyncio.get_running_loop()
    if _redis_checked:
        if _redis_client is None or _redis_loop is current_loop:
            return _redis_client
        # redis.asyncio clients are event-loop-bound. TestClient and
        # other embedded ASGI runners may create multiple loops in one
        # process; reusing the old client makes later lock releases fail
        # and leaves Redis keys stuck until TTL.
        await close_redis_client(_redis_client)
        _redis_client = None
        _redis_checked = False
        _redis_loop = None
    _redis_checked = True
    try:
        from config.settings import REDIS_URL
    except Exception:  # noqa: BLE001
        return None
    if not REDIS_URL:
        return None
    try:
        import redis.asyncio as aioredis  # type: ignore[import-not-found]

        _redis_client = aioredis.from_url(REDIS_URL, decode_responses=True)
        _redis_loop = current_loop
        logger.info(f"Redis connected ({REDIS_URL.split('@')[-1]})")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Redis unavailable, callers will use in-memory fallback: {e}")
        _redis_client = None
        _redis_loop = None
    return _redis_client


async def close_shared_redis() -> None:
    """Close and drop the cached Redis client."""
    global _redis_client, _redis_checked, _redis_loop
    client = _redis_client
    _redis_client = None
    _redis_checked = False
    _redis_loop = None
    if client is not None:
        await close_redis_client(client)


def reset_shared_redis() -> None:
    """Drop the cached client so the next call rebuilds it.

    ``redis.asyncio`` binds its connection pool to the event loop that
    first uses it. Production has one long-lived loop, so the
    process-lifetime cache is correct there. The test suite runs each
    async test on a fresh event loop; a client cached on test A's loop
    raises ``Event loop is closed`` for every operation in test B,
    silently defeating the Redis-backed paths (e.g. the request-dedup
    compare-and-delete that frees ``agentflow_request_lock:*`` keys).
    Resetting per test forces a rebuild on the current loop.
    """
    global _redis_client, _redis_checked, _redis_loop
    client = _redis_client
    _redis_client = None
    _redis_checked = False
    _redis_loop = None
    if client is not None:
        _close_redis_client_sync(client)
