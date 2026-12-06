"""Process-wide async Redis client built lazily from ``REDIS_URL``.

``get_shared_redis`` returns one cached ``redis.asyncio`` client per event loop,
or None when ``REDIS_URL`` is unset or invalid. The module also provides
``redis_key_segment`` for key namespaces and helpers to close clients.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
from typing import Any

from config import settings
from framework.logging.enhanced_logger import get_logger
from framework.utils.async_tasks import fire_and_forget

logger = get_logger()

_redis_client: Any | None = None
_redis_checked = False
_redis_loop: asyncio.AbstractEventLoop | None = None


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
    redis_url = settings.REDIS_URL
    if not redis_url:
        return None
    import redis.asyncio as aioredis  # type: ignore[import-not-found]

    try:
        _redis_client = aioredis.from_url(redis_url, decode_responses=True)
        _redis_loop = current_loop
        logger.info(f"Redis client configured ({redis_url.split('@')[-1]})")
    except ValueError as e:
        logger.warning(f"REDIS_URL is invalid, shared Redis client disabled: {e}")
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
