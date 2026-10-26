"""Bounded per-process TTL + LRU cache.

Every in-process cache in agentflow wants the same three properties and had
been re-deriving them: entries expire after a fixed window, the map cannot grow
without bound, and the least-recently-used entry is the one that goes. Six
hand-rolled copies of that bookkeeping existed before this module — two of them
(the tenant-config caches) had skipped the bound entirely and grew one entry per
tenant forever.

Design notes
------------

**Monotonic clock.** Expiry is measured with :func:`time.monotonic`, so a wall
clock adjustment cannot resurrect an expired entry or expire a live one.

**A sentinel, not ``None``.** ``None`` is a real cached answer for several
callers ("this tenant has no budget override"), so :meth:`TtlLruCache.get`
returns :data:`MISSING` on a miss instead. It is a single-member enum rather
than a bare ``object()`` because type checkers narrow ``is MISSING`` on enum
members, which keeps ``V`` intact on the hit branch.

**No lock, no copies.** Every caller today runs on one event loop and the
underlying ``OrderedDict`` operations are individually atomic under CPython, so
a lock would buy nothing but contention. Values are stored and handed back by
reference; a caller that shares a mutable value across tenants owns making that
value read-only (see ``framework/guardrails/plan_cache.py``), which is cheaper
and louder than copying on every read.

**Not the distributed cache.** ``framework/utils/shared_cache.py`` layers Redis
on top of this for caches whose cold-fetch cost is worth sharing across
workers. Use this directly only when per-worker state is the intent.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Iterator
import enum
import time
from typing import Generic, TypeVar, cast

K = TypeVar("K")
V = TypeVar("V")


class _Missing(enum.Enum):
    """Type of :data:`MISSING`. Single-member so ``is`` comparisons narrow."""

    TOKEN = enum.auto()


MISSING = _Missing.TOKEN
"""Returned by :meth:`TtlLruCache.get` when a key is absent or expired.

Compare with ``is``::

    value = cache.get(key)
    if value is not MISSING:
        return value
"""


class TtlLruCache(Generic[K, V]):
    """A dict that forgets: entries expire on TTL and evict on capacity.

    Args:
        max_entries: Hard bound on stored entries. Inserting past it drops the
            least-recently-used entry. Must be at least 1.
        ttl_seconds: How long an entry stays live after it is written. Reading
            an entry does not extend its life — it only refreshes LRU position,
            so the staleness window a caller advertises is the real one. Must
            be positive.

    ``get`` and ``set`` are both O(1). Expired entries are dropped lazily on
    read rather than swept, so a key nobody reads again occupies a slot until
    capacity pressure evicts it.
    """

    __slots__ = ("_max_entries", "_store", "_ttl_seconds")

    def __init__(self, *, max_entries: int, ttl_seconds: float) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be at least 1")
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        self._store: OrderedDict[K, tuple[V, float]] = OrderedDict()
        self._max_entries = max_entries
        self._ttl_seconds = ttl_seconds

    def get(self, key: K) -> V | _Missing:
        """Return the live value for ``key``, or :data:`MISSING`."""
        entry = self._store.get(key)
        if entry is None:
            return MISSING
        value, expires_at = entry
        if time.monotonic() >= expires_at:
            del self._store[key]
            return MISSING
        self._store.move_to_end(key)
        return value

    def set(self, key: K, value: V) -> None:
        """Store ``value`` under ``key`` and restart its TTL.

        At most one entry can be over capacity after a single insert, so the
        eviction is a single check rather than a drain loop.
        """
        self._store[key] = (value, time.monotonic() + self._ttl_seconds)
        self._store.move_to_end(key)
        if len(self._store) > self._max_entries:
            self._store.popitem(last=False)

    def delete(self, key: K) -> None:
        """Drop ``key`` if present. Absent keys are not an error."""
        self._store.pop(key, None)

    def delete_where(self, predicate: Callable[[K], bool]) -> None:
        """Drop every key ``predicate`` accepts.

        The workhorse for scoped invalidation: tenant-keyed caches pass
        ``lambda key: key[0] == tenant``, string-keyed ones pass
        ``str.startswith``. Keys are materialised first so the predicate sees a
        stable view.
        """
        for key in [key for key in self._store if predicate(key)]:
            del self._store[key]

    def clear(self) -> None:
        """Drop everything."""
        self._store.clear()

    def __contains__(self, key: object) -> bool:
        """Whether ``key`` has a live entry. Does not touch LRU position."""
        entry = self._store.get(cast(K, key))
        return entry is not None and time.monotonic() < entry[1]

    def __len__(self) -> int:
        """Stored entries, including any that have expired but not been read."""
        return len(self._store)

    def __iter__(self) -> Iterator[K]:
        """Keys in LRU order, least-recently-used first."""
        return iter(self._store)


__all__ = ["MISSING", "TtlLruCache"]
