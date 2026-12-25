"""One in-flight read shared by every caller that joins it."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Generic, TypeVar

from agentflow_core.utils.async_tasks import cancel_and_drain

T = TypeVar("T")


@dataclass(slots=True, eq=False)
class SharedRead(Generic[T]):
    """Share one read task between callers without letting any caller's cancellation stop it for the others.

    When the last caller leaves before the read finishes, that caller cancels the read and waits for its cleanup,
    even if it is cancelled again meanwhile. A closing read accepts no new callers; owners start a fresh read instead.
    """

    task: asyncio.Future[T]
    waiters: int = field(default=0, init=False)
    closing: bool = field(default=False, init=False)

    @asynccontextmanager
    async def join(self) -> AsyncIterator[T]:
        if self.closing:
            raise RuntimeError("The shared read is closing; start a new read instead of joining it.")
        self.waiters += 1
        try:
            yield await asyncio.shield(self.task)
        finally:
            self.waiters -= 1
            if self.waiters == 0 and not self.task.done():
                self.closing = True
                await cancel_and_drain((self.task,))
