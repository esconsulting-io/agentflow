from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import pytest

from framework.context.tool_context import ensure_request_cache
from framework.integrations.availability import resolve_request_cached_integration_availability
from framework.utils.single_flight_cache import SingleFlightTtlCache

pytestmark = [pytest.mark.component, pytest.mark.asyncio]


@pytest.mark.parametrize("kind", ["availability", "provider_cache"])
async def test_last_waiter_owns_cleanup_even_when_cancelled_again(kind: str) -> None:
    started, cleaning, release, finished = (asyncio.Event() for _ in range(4))
    cache: SingleFlightTtlCache[str, str] = SingleFlightTtlCache(name="lifecycle", max_entries=2, ttl_seconds=60)
    ensure_request_cache()

    async def read(load: Callable[[], Awaitable[str]]) -> str:
        if kind == "availability":
            return await resolve_request_cached_integration_availability(("lifecycle", kind), load)
        return await cache.get_or_load("query", load)

    async def load() -> str:
        started.set()
        try:
            await asyncio.Future()
        finally:
            cleaning.set()
            await release.wait()
            finished.set()
        return "unused"

    async def replacement() -> str:
        return "fresh"

    caller = asyncio.create_task(read(load))
    await started.wait()
    try:
        caller.cancel()
        await cleaning.wait()
        assert not caller.done(), "The request returned while its provider was still cleaning up"
        caller.cancel()
        assert await read(replacement) == "fresh"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert finished.is_set(), "A second cancellation interrupted provider cleanup"
    finally:
        release.set()
        await asyncio.gather(caller, return_exceptions=True)
