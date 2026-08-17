"""Shared-cache abstraction: Redis when ``REDIS_URL`` is set, in-process
TTL+LRU fallback otherwise.

Purpose
-------

Several hot-path caches in agentflow are per-worker (settings, history
snapshots, prompt context, etc.). Under multi-worker deployments, every worker
pays the cold-fetch cost independently: N replicas → N × the latency and
N × the backend load for the first request per (cache_key) per TTL window.

This module gives those caches a drop-in replacement that:

- Uses Redis when available, so cache hits are shared across all workers
  (one cold fetch per cluster per TTL window instead of one per worker)
- Falls back to the in-process TTL+LRU when Redis is unavailable or when
  a Redis operation fails mid-request, so we never crash a hot path on
  cache infrastructure failure
- Bounds and catches every Redis call so transient Redis hiccups don't
  cascade to user-visible failures
- Emits hit/miss metrics via the observability client so we can graph
  each cache's contribution

The API is deliberately small: ``get(key)``, ``set(key, value)``. Values
must be JSON-serializable. Keys are namespaced by a cache name so one
Redis instance can back multiple caches without collisions.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import json
import time
from typing import Any
from weakref import WeakSet

from framework.logging.enhanced_logger import get_logger
from framework.utils.redis_pool import close_redis_client

logger = get_logger()
_shared_cache_instances: WeakSet[SharedCache] = WeakSet()
_REDIS_OPERATION_TIMEOUT_SECONDS = 1.0
_REDIS_DELETE_BATCH_SIZE = 500


class _InProcessTTLLRU:
    """Per-process TTL + LRU fallback, used when Redis is unavailable.

    Intentionally a tiny internal class rather than a full cache
    implementation — this is the *fallback*, not the preferred backend.
    Bounded, self-evicting, single-process. Not thread-safe beyond
    CPython dict atomicity (reads and writes are atomic individually,
    interleaved reads and writes on the same key are not linearizable).
    """

    __slots__ = ("_store", "_max_size", "_ttl_sec")

    def __init__(self, *, max_size: int, ttl_sec: float) -> None:
        self._store: OrderedDict[str, tuple[Any, float]] = OrderedDict()
        self._max_size = max_size
        self._ttl_sec = ttl_sec

    def get(self, key: str) -> Any | None:
        entry = self._store.get(key)
        if entry is None:
            return None
        value, written_at = entry
        if time.monotonic() - written_at > self._ttl_sec:
            self._store.pop(key, None)
            return None
        self._store.move_to_end(key)
        return value

    def set(self, key: str, value: Any) -> None:
        if key in self._store:
            self._store[key] = (value, time.monotonic())
            self._store.move_to_end(key)
            return
        while len(self._store) >= self._max_size:
            self._store.popitem(last=False)
        self._store[key] = (value, time.monotonic())

    def delete(self, key: str) -> None:
        self._store.pop(key, None)

    def delete_prefix(self, prefix: str) -> None:
        for key in tuple(self._store):
            if key.startswith(prefix):
                self._store.pop(key, None)


class SharedCache:
    """A shared cache with Redis-first, in-process fallback.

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
        namespace: Optional deployment-level prefix (e.g. environment name)
            so dev/staging/prod can share a Redis instance without key
            collisions.
    """

    def __init__(
        self,
        *,
        cache_name: str,
        ttl_sec: float,
        max_local_entries: int = 500,
        namespace: str | None = None,
    ) -> None:
        if not cache_name or not cache_name.strip():
            raise ValueError("cache_name must be a non-empty string")
        self._cache_name = cache_name.strip()
        self._ttl_sec = float(ttl_sec)
        self._namespace = (namespace or "").strip()
        self._local = _InProcessTTLLRU(max_size=max_local_entries, ttl_sec=ttl_sec)
        self._redis: Any | None = None
        self._redis_checked = False
        _shared_cache_instances.add(self)

    @property
    def cache_name(self) -> str:
        return self._cache_name

    def _redis_key(self, key: str) -> str:
        parts = ["agentflow_cache"]
        if self._namespace:
            parts.append(self._namespace)
        parts.append(self._cache_name)
        parts.append(key)
        return ":".join(parts)

    async def _get_redis(self) -> Any | None:
        """Lazy-load a Redis client on first use. Returns None when
        ``REDIS_URL`` is unset or when the client library is missing.
        """
        if self._redis_checked:
            return self._redis
        self._redis_checked = True
        try:
            from config.settings import REDIS_URL
        except Exception:  # noqa: BLE001 — config import is infallible in practice
            return None
        if not REDIS_URL:
            return None
        try:
            import redis.asyncio as aioredis  # type: ignore[import-not-found]

            self._redis = aioredis.from_url(REDIS_URL, decode_responses=True)
            logger.info(f"SharedCache[{self._cache_name}]: Redis backend initialized ({REDIS_URL.split('@')[-1]})")
        except Exception as e:  # noqa: BLE001 — redis is optional
            logger.warning(f"SharedCache[{self._cache_name}]: Redis unavailable, using in-process fallback: {e}")
            self._redis = None
        return self._redis

    async def get(self, key: str) -> Any | None:
        """Return the cached value for ``key``, or None on miss / TTL expiry.

        **Local-first** read strategy: check the in-process LRU before
        hitting Redis. Same-worker consecutive reads (e.g. history
        rebuilder during a tool-call loop, settings reads across
        prompt-building stages) then pay O(1) instead of a Redis
        round-trip + JSON deserialization per call. Redis is still
        consulted on local miss, and Redis hits populate the local LRU
        so subsequent reads of the same key on the same worker short
        circuit. Writes always go to both backends via ``set()``.

        Consistency notes:
        - Cross-worker updates propagate at most one TTL later because
          worker B's local LRU has its own TTL. This matches the
          pre-SharedCache behavior where each worker had its own
          stale-for-TTL cache, so we're no worse off than before.
        - The history cache path layers an explicit incremental-delta
          query on top of ``get()``, so stale cross-worker snapshots
          get corrected by the next ``get_conversation_parts(min_seq=...)``
          call anyway.
        - Transient Redis outages are still survivable: the local LRU
          served whatever the worker last saw, and writes buffered in
          Redis propagate when it recovers.
        """
        local_value = self._local.get(key)
        if local_value is not None:
            _emit_metric(self._cache_name, hit=True, backend="local")
            return local_value

        redis_client = await self._get_redis()
        if redis_client is not None:
            try:
                async with asyncio.timeout(_REDIS_OPERATION_TIMEOUT_SECONDS):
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
                        logger.warning(f"SharedCache[{self._cache_name}]: Redis value for {key} is not valid JSON: {e}")
            except Exception as e:  # noqa: BLE001 — tolerate Redis hiccups
                logger.warning(f"SharedCache[{self._cache_name}]: Redis read failed for {key}: {e}")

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
        redis_client = await self._get_redis()
        if redis_client is None:
            return
        try:
            payload = await asyncio.to_thread(json.dumps, value)
        except (TypeError, ValueError) as e:
            logger.warning(
                f"SharedCache[{self._cache_name}]: value for {key} is not JSON-serializable, Redis write skipped: {e}"
            )
            return
        try:
            async with asyncio.timeout(_REDIS_OPERATION_TIMEOUT_SECONDS):
                await redis_client.set(self._redis_key(key), payload, ex=int(self._ttl_sec))
        except Exception as e:  # noqa: BLE001 — tolerate Redis hiccups
            logger.warning(f"SharedCache[{self._cache_name}]: Redis write failed for {key}: {e}")

    def set_local(self, key: str, value: Any) -> None:
        """Store ``value`` in only the in-process fallback.

        Hot paths can publish a cheap same-worker snapshot immediately and
        defer expensive JSON serialization / Redis writes to a background task.
        """
        self._local.set(key, value)

    async def delete(self, key: str) -> None:
        """Evict ``key`` from both backends.

        Used by write-through invalidation paths so a stored value never
        outlives the underlying source after an explicit mutation.
        Tolerates Redis hiccups; the local eviction is unconditional.
        """
        self._local.delete(key)
        redis_client = await self._get_redis()
        if redis_client is None:
            return
        try:
            async with asyncio.timeout(_REDIS_OPERATION_TIMEOUT_SECONDS):
                await redis_client.delete(self._redis_key(key))
        except Exception as e:  # noqa: BLE001 — tolerate Redis hiccups
            logger.warning(f"SharedCache[{self._cache_name}]: Redis delete failed for {key}: {e}")

    async def delete_prefix(self, prefix: str) -> None:
        """Evict every key beginning with ``prefix`` from both backends."""
        self._local.delete_prefix(prefix)
        redis_client = await self._get_redis()
        if redis_client is None:
            return
        try:
            pattern = f"{self._redis_key(prefix)}*"
            cursor = 0
            while True:
                async with asyncio.timeout(_REDIS_OPERATION_TIMEOUT_SECONDS):
                    cursor, redis_keys = await redis_client.scan(
                        cursor=cursor,
                        match=pattern,
                        count=_REDIS_DELETE_BATCH_SIZE,
                    )
                for batch_start in range(0, len(redis_keys), _REDIS_DELETE_BATCH_SIZE):
                    async with asyncio.timeout(_REDIS_OPERATION_TIMEOUT_SECONDS):
                        await redis_client.delete(*redis_keys[batch_start : batch_start + _REDIS_DELETE_BATCH_SIZE])
                if cursor == 0:
                    break
        except Exception as e:  # noqa: BLE001 — tolerate Redis hiccups
            logger.warning(f"SharedCache[{self._cache_name}]: Redis prefix delete failed for {prefix}: {e}")

    async def aclose(self) -> None:
        """Close this cache's Redis client, if one was opened."""
        redis_client = self._redis
        self._redis = None
        self._redis_checked = False
        if redis_client is not None:
            await close_redis_client(redis_client)


async def close_shared_cache_clients() -> None:
    """Close Redis clients owned by all live SharedCache instances."""
    for cache in list(_shared_cache_instances):
        await cache.aclose()


def _emit_metric(cache_name: str, *, hit: bool, backend: str) -> None:
    """Emit a ``shared_cache`` counter for every cache operation.

    Tags:
    - ``cache:{name}`` — which cache (user_profile, settings, etc.)
    - ``outcome:{hit|miss}``
    - ``backend:{redis|local|none}`` — where the hit came from, or
      ``none`` for a full miss across all backends
    """
    from framework.observability.metrics import safe_increment

    outcome = "hit" if hit else "miss"
    safe_increment(
        "shared_cache",
        tags=[f"cache:{cache_name}", f"outcome:{outcome}", f"backend:{backend}"],
    )
