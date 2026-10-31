"""Bound bundled prompt SQL reads per database, across overlapping builds.

Acquire before opening a session; release before rendering or remote I/O. The
budget does not replace pool admission or apply to arbitrary extension code.
Each concurrent reader still owns its own session. No tenant data is cached.
"""

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Any
from weakref import WeakKeyDictionary

_PROMPT_READ_CONCURRENCY = 4
_active: ContextVar[bool] = ContextVar("prompt_database_reads", default=False)
_gates: WeakKeyDictionary[asyncio.AbstractEventLoop, WeakKeyDictionary[Any, asyncio.Semaphore]] = WeakKeyDictionary()


@contextmanager
def prompt_database_reads() -> Iterator[None]:
    """Enable the SQL budget for this builder and its child tasks."""
    token = _active.set(True)
    try:
        yield
    finally:
        _active.reset(token)


@asynccontextmanager
async def prompt_database_read(db: Any) -> AsyncIterator[None]:
    """Reserve one short SQL read, without holding a connection while queued."""
    if not _active.get():
        yield
        return
    loop = asyncio.get_running_loop()
    gates = _gates.setdefault(loop, WeakKeyDictionary())
    gate = gates.get(db)
    if gate is None:
        gate = asyncio.Semaphore(_PROMPT_READ_CONCURRENCY)
        gates[db] = gate
    async with gate:
        yield
