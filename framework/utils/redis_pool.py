"""Shared lazy-initialised async Redis client.

Both request_dedup and sleep_time need the same pattern: try to connect
to REDIS_URL once, cache the result, fall back to None (callers use
in-memory fallback). This module owns the single connection so a fix
or config change applies everywhere.
"""

from __future__ import annotations

from typing import Any

from framework.logging.enhanced_logger import get_logger

logger = get_logger()

_redis_client: Any | None = None
_redis_checked = False


async def get_shared_redis() -> Any | None:
    """Return a shared async Redis client, or None when unavailable."""
    global _redis_client, _redis_checked
    if _redis_checked:
        return _redis_client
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
        logger.info(f"Redis connected ({REDIS_URL.split('@')[-1]})")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Redis unavailable, callers will use in-memory fallback: {e}")
        _redis_client = None
    return _redis_client
