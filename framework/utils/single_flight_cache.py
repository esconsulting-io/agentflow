"""Per-process TTL cache whose misses share one in-flight load per key.

Paid or slow provider reads (web search, page fetches, YouTube search) are often repeated within minutes, and the
model frequently issues identical calls in parallel. ``SingleFlightTtlCache`` serves a live entry from a
:class:`~framework.utils.local_ttl_cache.TtlLruCache`, joins a load already running for the same key, or starts one.
Every waiter shares the load's outcome, including its exception; only values ``should_cache`` accepts are stored.
Callers key entries by tenant so a value is never reused across tenants.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Hashable
from typing import Generic, TypeVar

from framework.logging.enhanced_logger import get_logger
from framework.utils.local_ttl_cache import MISSING, TtlLruCache

logger = get_logger()

K = TypeVar("K", bound=Hashable)
V = TypeVar("V")


class SingleFlightTtlCache(Generic[K, V]):
    """TTL + LRU cache with single-flight loading; ``name`` prefixes its ``<name>.cache_hit`` debug events."""

    def __init__(
        self,
        *,
        name: str,
        max_entries: int,
        ttl_seconds: float,
        should_cache: Callable[[V], bool] | None = None,
    ) -> None:
        self._name = name
        self._cache: TtlLruCache[K, V] = TtlLruCache(max_entries=max_entries, ttl_seconds=ttl_seconds)
        self._inflight: dict[K, asyncio.Task[V]] = {}
        self._waiters: dict[asyncio.Task[V], int] = {}
        self._should_cache = should_cache

    async def get_or_load(self, key: K, load: Callable[[], Awaitable[V]]) -> V:
        cached = self._cache.get(key)
        if cached is not MISSING:
            logger.debug(f"{self._name} served from cache", event=f"{self._name}.cache_hit")
            return cached

        task = self._inflight.get(key)
        if task is None:
            task = asyncio.create_task(self._load_and_store(key, load))
            self._inflight[key] = task
            task.add_done_callback(lambda done, key=key: self._finish(key, done))
        else:
            logger.debug(f"{self._name} joined an in-flight load", event=f"{self._name}.inflight_join")
        self._waiters[task] = self._waiters.get(task, 0) + 1
        try:
            return await asyncio.shield(task)
        finally:
            remaining = self._waiters[task] - 1
            if remaining:
                self._waiters[task] = remaining
            else:
                del self._waiters[task]
                if not task.done():
                    # Keep a shared read alive for other callers, but own and drain work nobody needs.
                    if self._inflight.get(key) is task:
                        del self._inflight[key]
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    async def _load_and_store(self, key: K, load: Callable[[], Awaitable[V]]) -> V:
        value = await load()
        if self._should_cache is None or self._should_cache(value):
            self._cache.set(key, value)
        return value

    def _finish(self, key: K, task: asyncio.Task[V]) -> None:
        if self._inflight.get(key) is task:
            del self._inflight[key]
        if not task.cancelled():
            # Every waiter re-raises the shared outcome itself; retrieving it here keeps an outcome whose waiters were
            # all cancelled from being reported as an unretrieved task exception.
            task.exception()


__all__ = ["SingleFlightTtlCache"]
