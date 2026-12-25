"""Track and stop the process-local integration follow-up tasks."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager

from agentflow_core.database.connection import get_current_tenant


class _RunningFollowUps:
    """The stop events of this worker's running follow-ups, by (tenant, request); an entry lives while one runs."""

    __slots__ = ("_stops",)

    def __init__(self) -> None:
        self._stops: dict[tuple[str | None, str], set[asyncio.Event]] = {}

    def stop(self, key: tuple[str | None, str]) -> None:
        for token in self._stops.get(key, ()):
            token.set()

    @contextmanager
    def running(self, key: tuple[str | None, str]) -> Iterator[asyncio.Event]:
        stop = asyncio.Event()
        self._stops.setdefault(key, set()).add(stop)
        try:
            yield stop
        finally:
            self._stops[key].discard(stop)
            if not self._stops[key]:
                del self._stops[key]


_running_follow_ups = _RunningFollowUps()


def stop_local_integration_follow_up(request_id: str) -> None:
    _running_follow_ups.stop((get_current_tenant(), request_id))
