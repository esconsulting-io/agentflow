"""Per-event-loop values: admission semaphores, locks and caches that must never cross loops.

asyncio primitives bind to the loop that first waits on them, so a process that runs more than one loop (worker
threads, tests) needs one instance per loop. These owners hold that map and never keep a closed loop alive.

- ``LoopLocal(factory)``: one value per loop, kept for the loop's lifetime.
- ``LoopLocal(factory, while_used=True)``: one value per loop, dropped as soon as nothing else references it, so an
  idle semaphore is rebuilt (with current settings) on next use. A contended semaphore references its loop, which is
  why such values must not be held strongly by loop.
- ``LoopKeyed(factory)``: per loop, one value per key, each dropped once nothing references it (per-tenant or
  per-conversation locks that only live while someone waits on them).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Hashable
from typing import Generic, TypeVar
from weakref import WeakKeyDictionary, WeakValueDictionary

T = TypeVar("T")
K = TypeVar("K", bound=Hashable)


class LoopLocal(Generic[T]):
    """One value per running event loop, created by ``factory`` on first use in that loop."""

    __slots__ = ("_factory", "_values")

    def __init__(self, factory: Callable[[], T], *, while_used: bool = False) -> None:
        self._factory = factory
        self._values: (
            WeakKeyDictionary[asyncio.AbstractEventLoop, T] | WeakValueDictionary[asyncio.AbstractEventLoop, T]
        ) = WeakValueDictionary() if while_used else WeakKeyDictionary()

    def get(self) -> T:
        """The running loop's value. Must be called from inside a running loop."""
        loop = asyncio.get_running_loop()
        value = self._values.get(loop)
        if value is None:
            value = self._factory()
            self._values[loop] = value
        return value

    def pop(self) -> T | None:
        """Remove and return the running loop's value, or None when it has none."""
        return self._values.pop(asyncio.get_running_loop(), None)


class LoopKeyed(Generic[K, T]):
    """Per running event loop, one value per key; each value lives only while something references it."""

    __slots__ = ("_factory", "_maps")

    def __init__(self, factory: Callable[[], T]) -> None:
        self._factory = factory
        self._maps: WeakKeyDictionary[asyncio.AbstractEventLoop, WeakValueDictionary[K, T]] = WeakKeyDictionary()

    def get(self, key: K) -> T:
        """The running loop's value for ``key``. Must be called from inside a running loop."""
        loop = asyncio.get_running_loop()
        values = self._maps.get(loop)
        if values is None:
            values = WeakValueDictionary()
            self._maps[loop] = values
        value = values.get(key)
        if value is None:
            value = self._factory()
            values[key] = value
        return value
