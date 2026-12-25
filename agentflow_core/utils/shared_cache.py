"""Two-tier JSON cache: a per-worker TTL+LRU map in front of the shared Redis.

``SharedCache`` stores JSON-serializable values under
``agentflow_cache:<cache_name>:<key>`` in the process's shared Redis client
(``framework.utils.redis_pool.get_shared_redis``) and in a bounded in-process
TTL+LRU map. Without ``REDIS_URL`` it is a local-only cache. Every Redis call
is bounded by a timeout, and a Redis failure is logged and served from the
local map instead of failing the caller. Each operation emits a
``shared_cache`` hit/miss metric tagged with the cache name and backend.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from agentflow_core.observability import metrics
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import exception_log_data
from agentflow_core.utils.local_ttl_cache import MISSING, TtlLruCache
from agentflow_core.utils.redis_pool import get_shared_redis

logger = get_logger()
REDIS_OPERATION_TIMEOUT_SECONDS = 1.0
_REDIS_DELETE_BATCH_SIZE = 500


class SharedCache:
    """A two-tier cache: an in-process TTL+LRU map in front of the shared Redis client.

    Keys are automatically namespaced with ``cache_name`` so one Redis
    instance can back multiple independent caches. Values must be
    JSON-serializable — non-trivial objects (dataclasses, Pydantic models)
    should be converted to dicts by the caller before ``set``.

    Args:
        cache_name: A short stable identifier (e.g. ``"user_profile"``).
            Used as the Redis key prefix and as the metric tag. Must only
            contain characters safe for Redis keys.
        ttl_sec: TTL applied to both Redis and the in-process fallback.
        max_local_entries: Bound for the in-process fallback. Not enforced
            on Redis (use Redis's own eviction policy).
    """

    def __init__(
        self,
        *,
        cache_name: str,
        ttl_sec: float,
        max_local_entries: int = 500,
    ) -> None:
        if not cache_name or not cache_name.strip():
            raise ValueError("cache_name must be a non-empty string")
        self._cache_name = cache_name.strip()
        self._ttl_sec = float(ttl_sec)
        self._local: TtlLruCache[str, Any] = TtlLruCache(max_entries=max_local_entries, ttl_seconds=ttl_sec)

    @property
    def cache_name(self) -> str:
        return self._cache_name

    def _redis_key(self, key: str) -> str:
        return f"agentflow_cache:{self._cache_name}:{key}"

    async def get(self, key: str) -> Any | None:
        """Return the cached value for ``key``, or None on miss / TTL expiry.

        Reads the in-process map first, then Redis on a local miss. A Redis
        hit is stored in the in-process map so later reads of that key on this
        worker skip Redis. ``set()`` writes both tiers.

        Consistency: each worker's in-process entry lives for up to one TTL,
        so a value written by another worker can be stale here for up to one
        TTL. A Redis error or timeout is logged and treated as a miss.
        """
        local_value = self._local.get(key)
        if local_value is not MISSING:
            _emit_metric(self._cache_name, hit=True, backend="local")
            return local_value

        redis_client = await get_shared_redis()
        if redis_client is not None:
            try:
                async with asyncio.timeout(REDIS_OPERATION_TIMEOUT_SECONDS):
                    raw = await redis_client.get(self._redis_key(key))
                if raw is not None:
                    try:
                        value = json.loads(raw)
                        # Populate the local LRU so the NEXT same-worker
                        # read short-circuits and serves from local
                        # instead of paying another Redis round trip.
                        self._local.set(key, value)
                        _emit_metric(self._cache_name, hit=True, backend="redis")
                        return value
                    except (TypeError, ValueError) as e:
                        logger.warning(
                            "SharedCache Redis value is not valid JSON",
                            event="shared_cache.read_invalid_json",
                            data={"cache_name": self._cache_name, "key": key, **exception_log_data(e)},
                        )
            except Exception as e:  # noqa: BLE001 — tolerate Redis hiccups
                logger.warning(
                    "SharedCache Redis read failed",
                    event="shared_cache.read_failed",
                    data={"cache_name": self._cache_name, "key": key, **exception_log_data(e)},
                    exc_info=True,
                )

        _emit_metric(self._cache_name, hit=False, backend="none")
        return None

    async def set(self, key: str, value: Any) -> None:
        """Store a JSON-serializable ``value`` in Redis (when available)
        and in the in-process fallback.

        Non-JSON-serializable values stay local and are skipped for Redis with
        a warning. Do not stringify unsupported objects into Redis; that
        changes the cache contract and corrupts readback shape.
        """
        self._local.set(key, value)
        redis_client = await get_shared_redis()
        if redis_client is None:
            return
        try:
            payload = await asyncio.to_thread(json.dumps, value)
        except (TypeError, ValueError) as e:
            logger.warning(
                "SharedCache value is not JSON-serializable, Redis write skipped",
                event="shared_cache.write_not_serializable",
                data={"cache_name": self._cache_name, "key": key, **exception_log_data(e)},
            )
            return
        try:
            async with asyncio.timeout(REDIS_OPERATION_TIMEOUT_SECONDS):
                await redis_client.set(self._redis_key(key), payload, ex=int(self._ttl_sec))
        except Exception as e:  # noqa: BLE001 — tolerate Redis hiccups
            logger.warning(
                "SharedCache Redis write failed",
                event="shared_cache.write_failed",
                data={"cache_name": self._cache_name, "key": key, **exception_log_data(e)},
                exc_info=True,
            )

    def set_local(self, key: str, value: Any) -> None:
        """Store ``value`` in only the in-process fallback.

        Hot paths can publish a cheap same-worker snapshot immediately and
        defer expensive JSON serialization / Redis writes to a background task.
        """
        self._local.set(key, value)

    def clear_local(self) -> None:
        """Drop every entry from the in-process map; Redis entries are left alone."""
        self._local.clear()

    async def delete(self, key: str) -> None:
        """Evict ``key`` from both backends.

        Used by write-through invalidation paths so a stored value never
        outlives the underlying source after an explicit mutation.
        Tolerates Redis hiccups; the local eviction is unconditional.
        """
        self._local.delete(key)
        redis_client = await get_shared_redis()
        if redis_client is None:
            return
        try:
            async with asyncio.timeout(REDIS_OPERATION_TIMEOUT_SECONDS):
                await redis_client.delete(self._redis_key(key))
        except Exception as e:  # noqa: BLE001 — tolerate Redis hiccups
            logger.warning(
                "SharedCache Redis delete failed",
                event="shared_cache.delete_failed",
                data={"cache_name": self._cache_name, "key": key, **exception_log_data(e)},
                exc_info=True,
            )

    async def delete_prefix(self, prefix: str) -> None:
        """Evict every key beginning with ``prefix`` from both backends."""
        self._local.delete_where(lambda local_key: local_key.startswith(prefix))
        redis_client = await get_shared_redis()
        if redis_client is None:
            return
        try:
            pattern = f"{self._redis_key(prefix)}*"
            cursor = 0
            while True:
                async with asyncio.timeout(REDIS_OPERATION_TIMEOUT_SECONDS):
                    cursor, redis_keys = await redis_client.scan(
                        cursor=cursor,
                        match=pattern,
                        count=_REDIS_DELETE_BATCH_SIZE,
                    )
                for batch_start in range(0, len(redis_keys), _REDIS_DELETE_BATCH_SIZE):
                    async with asyncio.timeout(REDIS_OPERATION_TIMEOUT_SECONDS):
                        await redis_client.delete(*redis_keys[batch_start : batch_start + _REDIS_DELETE_BATCH_SIZE])
                if cursor == 0:
                    break
        except Exception as e:  # noqa: BLE001 — tolerate Redis hiccups
            logger.warning(
                "SharedCache Redis prefix delete failed",
                event="shared_cache.prefix_delete_failed",
                data={"cache_name": self._cache_name, "prefix": prefix, **exception_log_data(e)},
                exc_info=True,
            )


def _emit_metric(cache_name: str, *, hit: bool, backend: str) -> None:
    """Emit a ``shared_cache`` counter for every cache operation.

    Tags:
    - ``cache:{name}`` — which cache (user_profile, settings, etc.)
    - ``outcome:{hit|miss}``
    - ``backend:{redis|local|none}`` — where the hit came from, or
      ``none`` for a full miss across all backends
    """

    outcome = "hit" if hit else "miss"
    metrics.safe_increment(
        "shared_cache",
        tags=[f"cache:{cache_name}", f"outcome:{outcome}", f"backend:{backend}"],
    )
