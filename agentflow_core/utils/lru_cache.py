"""Bounded, locked, per-process LRU cache.

The owned replacement for a module-level ``OrderedDict`` used as a cache: every operation holds one lock, so the
cache is safe to share between the event loop and worker threads, and the total weight never exceeds ``max_weight``.
The weight of an entry defaults to 1 (a count bound); pass ``weigh`` to bound by bytes instead. An entry heavier than
the whole budget is not stored.

Use ``framework.utils.local_ttl_cache.TtlLruCache`` when entries must also expire.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Iterator
import threading
from typing import Generic, TypeVar

from agentflow_core.utils.local_ttl_cache import MISSING, _Missing

K = TypeVar("K")
V = TypeVar("V")


def _unit_weight(_key: object, _value: object) -> int:
    return 1


class LruCache(Generic[K, V]):
    """A locked LRU map bounded by total weight; reads refresh recency, inserts evict least-recently-used first."""

    __slots__ = ("_entries", "_lock", "_max_weight", "_weigh", "_weight")

    def __init__(self, *, max_weight: int, weigh: Callable[[K, V], int] = _unit_weight) -> None:
        if max_weight < 1:
            raise ValueError("max_weight must be at least 1")
        self._entries: OrderedDict[K, tuple[V, int]] = OrderedDict()
        self._lock = threading.Lock()
        self._max_weight = max_weight
        self._weigh = weigh
        self._weight = 0

    def get(self, key: K) -> V | _Missing:
        """Return the value for ``key`` and mark it most recently used, or :data:`MISSING`."""
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return MISSING
            self._entries.move_to_end(key)
            return entry[0]

    def set(self, key: K, value: V) -> None:
        """Store ``value`` as most recently used, evicting least-recently-used entries over the weight budget."""
        weight = self._weigh(key, value)
        with self._lock:
            previous = self._entries.pop(key, None)
            if previous is not None:
                self._weight -= previous[1]
            if weight > self._max_weight:
                return
            self._entries[key] = (value, weight)
            self._weight += weight
            while self._weight > self._max_weight:
                _old_key, (_old_value, old_weight) = self._entries.popitem(last=False)
                self._weight -= old_weight

    def add(self, key: K, value: V) -> bool:
        """Store ``value`` unless ``key`` is already stored; ``True`` when this call stored it (a once-per-key gate)."""
        weight = self._weigh(key, value)
        with self._lock:
            if key in self._entries:
                self._entries.move_to_end(key)
                return False
            if weight > self._max_weight:
                return True
            self._entries[key] = (value, weight)
            self._weight += weight
            while self._weight > self._max_weight:
                _old_key, (_old_value, old_weight) = self._entries.popitem(last=False)
                self._weight -= old_weight
            return True

    def delete(self, key: K) -> None:
        """Drop ``key`` if present."""
        with self._lock:
            entry = self._entries.pop(key, None)
            if entry is not None:
                self._weight -= entry[1]

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._weight = 0

    @property
    def weight(self) -> int:
        """Total weight of the stored entries."""
        return self._weight

    def __contains__(self, key: object) -> bool:
        """Whether ``key`` is stored. Does not touch recency."""
        with self._lock:
            return key in self._entries

    def __len__(self) -> int:
        return len(self._entries)

    def __iter__(self) -> Iterator[K]:
        """A snapshot of the keys, least recently used first."""
        with self._lock:
            return iter(list(self._entries))
