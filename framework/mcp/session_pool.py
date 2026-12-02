"""Keep each reusable MCP SDK transport inside its owning asyncio task."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from contextvars import Context
from dataclasses import dataclass, field
from typing import NamedTuple

from anyio import BrokenResourceError, CancelScope, ClosedResourceError, EndOfStream
import httpx2 as httpx
from mcp.shared.exceptions import MCPError

from framework.mcp.connection import McpConnection, McpSessionInfo, TransportFailure

Session = tuple[McpConnection, McpSessionInfo]
SessionFactory = Callable[[], AbstractAsyncContextManager[Session]]


class McpSessionScope(NamedTuple):
    tenant: str
    user: str
    conversation: str
    agent: str | None
    server: str


@dataclass(eq=False)
class _Entry:
    binding: tuple[str, str, str]
    ready: asyncio.Future[Session]
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    owner: asyncio.Task[None] | None = None
    borrowers: set[CancelScope] = field(default_factory=set)
    failure: Exception | None = None
    idle: asyncio.TimerHandle | None = None
    last_used: float = 0


class McpSessionPool:
    def __init__(self, *, idle_seconds: float = 60, capacity: int = 128, capacity_wait_seconds: float = 1) -> None:
        self.idle_seconds = idle_seconds
        self.capacity = capacity
        self.capacity_wait_seconds = capacity_wait_seconds
        self.available = asyncio.Event()
        self.entries: dict[McpSessionScope, _Entry] = {}
        self.owners: set[asyncio.Task[None]] = set()

    def _owner_done(self, owner: asyncio.Task[None]) -> None:
        self.owners.discard(owner)
        self.available.set()

    def _retire(self, key: McpSessionScope, entry: _Entry) -> None:
        if self.entries.get(key) is entry:
            del self.entries[key]
        if entry.idle:
            entry.idle.cancel()
            entry.idle = None
        if not entry.borrowers:
            entry.stop.set()

    async def _own(self, key: McpSessionScope, entry: _Entry, factory: SessionFactory) -> None:
        try:
            async with factory() as session:
                entry.ready.set_result(session)
                await entry.stop.wait()
        except asyncio.CancelledError:
            entry.ready.cancel()
            raise
        except Exception as error:  # noqa: BLE001 - relay SDK initialization failures to all waiters
            entry.failure = error
            if not entry.ready.done():
                entry.ready.set_exception(error)
                entry.ready.exception()  # The last waiter may already have disconnected.
        finally:
            self._retire(key, entry)
            for scope in entry.borrowers:
                scope.cancel()

    @asynccontextmanager
    async def acquire(
        self, key: McpSessionScope, binding: tuple[str, str, str], factory: SessionFactory
    ) -> AsyncIterator[Session]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.capacity_wait_seconds
        while True:
            self.available.clear()
            entry = self.entries.get(key)
            if entry and entry.binding != binding:
                self._retire(key, entry)
                entry = None
            if entry is not None:
                break
            if len(self.owners) < self.capacity:
                entry = self.entries[key] = _Entry(binding, loop.create_future(), last_used=loop.time())
                entry.owner = loop.create_task(self._own(key, entry, factory), context=Context())
                self.owners.add(entry.owner)
                entry.owner.add_done_callback(self._owner_done)
                break
            idle = min(
                ((k, e) for k, e in self.entries.items() if not e.borrowers),
                key=lambda item: item[1].last_used,
                default=None,
            )
            if idle is not None:
                self._retire(*idle)
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise RuntimeError("MCP session capacity reached")
            try:
                async with asyncio.timeout(remaining):
                    if idle is not None and idle[1].owner is not None:
                        # Retire only the LRU victim, but include remote DELETE cleanup in admission's deadline.
                        await asyncio.shield(idle[1].owner)
                    else:
                        await self.available.wait()
            except TimeoutError as exc:
                raise RuntimeError("MCP session capacity reached") from exc
        if entry.idle:
            entry.idle.cancel()
            entry.idle = None
        scope = CancelScope()
        entry.borrowers.add(scope)
        try:
            with scope:
                yield await asyncio.shield(entry.ready)
            if scope.cancel_called:
                if entry.failure is not None:
                    raise entry.failure
                raise RuntimeError("MCP session closed during request")
        except MCPError as exc:
            # Retire rejected transports without authorizing an execution replay.
            if isinstance(exc.data, TransportFailure) or exc.code in (-32700, -32600, 32600):
                self._retire(key, entry)
            raise
        except (BrokenResourceError, ClosedResourceError, EndOfStream, httpx.TransportError):
            self._retire(key, entry)
            raise
        finally:
            entry.borrowers.discard(scope)
            entry.last_used = loop.time()
            self.available.set()
            if not entry.borrowers:
                if self.entries.get(key) is entry:
                    entry.idle = loop.call_later(self.idle_seconds, self._retire, key, entry, context=Context())
                else:
                    entry.stop.set()
                    if not entry.ready.done() and entry.owner:
                        entry.owner.cancel()

    async def close(self) -> None:
        for entry in self.entries.values():
            entry.ready.cancel()
        owners = tuple(self.owners)
        for owner in owners:
            owner.cancel()
        await asyncio.gather(*owners, return_exceptions=True)


# Each application worker owns its SDK transports on its own event loop.
_pools: dict[asyncio.AbstractEventLoop, McpSessionPool] = {}


def current_session_pool() -> McpSessionPool:
    loop = asyncio.get_running_loop()
    if loop not in _pools:
        _pools[loop] = McpSessionPool()
    return _pools[loop]


async def close_mcp_sessions() -> None:
    pool = _pools.pop(asyncio.get_running_loop(), None)
    if pool is not None:
        await pool.close()
