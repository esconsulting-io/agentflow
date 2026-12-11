"""One concurrency limit shared by several evaluation runs, granted in fair turns."""

from __future__ import annotations

import asyncio
from collections import Counter, deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager


class FairTurns:
    """At most ``limit`` turns at once across runs; a freed turn goes to the waiting run that holds the fewest.

    Runs holding equally many take turns in the order they last received one, so a run that starts while another
    fills the limit gets the next freed turn instead of waiting for that run to finish.
    """

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._held: Counter[str] = Counter()
        self._waiting: dict[str, deque[asyncio.Future[None]]] = {}

    @asynccontextmanager
    async def turn(self, run_id: str) -> AsyncIterator[None]:
        """Hold one turn for ``run_id`` inside the block, waiting for it first."""
        granted = asyncio.get_running_loop().create_future()
        self._waiting.setdefault(run_id, deque()).append(granted)
        self._grant()
        try:
            await granted
            yield
        finally:
            if granted.done() and not granted.cancelled():
                self._held[run_id] -= 1
                if not self._held[run_id]:
                    del self._held[run_id]
            self._grant()

    def _grant(self) -> None:
        while self._waiting and self._held.total() < self._limit:
            run_id = min(self._waiting, key=lambda waiting_run: self._held[waiting_run])
            # Reinserting the run's queue moves it behind the runs that have waited longer for a turn.
            queue = self._waiting.pop(run_id)
            granted = queue.popleft()
            if queue:
                self._waiting[run_id] = queue
            if not granted.cancelled():
                self._held[run_id] += 1
                granted.set_result(None)
