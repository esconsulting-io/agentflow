"""Shared provider work must live exactly as long as it has callers."""

import asyncio

import pytest

from agentflow_core.utils.single_flight_cache import SingleFlightTtlCache


@pytest.mark.parametrize("waiter_count", [1, 2])
async def test_last_cancelled_waiter_drains_the_loader_and_allows_a_fresh_read(waiter_count: int) -> None:
    cache: SingleFlightTtlCache[str, str] = SingleFlightTtlCache(name="test", max_entries=2, ttl_seconds=60)
    started, finished, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def load() -> str:
        started.set()
        try:
            await release.wait()
            return "abandoned"
        finally:
            finished.set()

    async def read(entered: asyncio.Event) -> str:
        entered.set()
        return await cache.get_or_load("query", load)

    callers = []
    for _ in range(waiter_count):
        entered = asyncio.Event()
        callers.append(asyncio.create_task(read(entered)))
        await entered.wait()
    await started.wait()
    try:
        for caller in callers:
            caller.cancel()
        await asyncio.gather(*callers, return_exceptions=True)
        assert finished.is_set(), "Provider work survived cancellation of every caller"

        async def replacement() -> str:
            return "fresh"

        assert await cache.get_or_load("query", replacement) == "fresh"
    finally:
        release.set()
        await asyncio.gather(*callers, return_exceptions=True)
        await asyncio.wait_for(finished.wait(), timeout=2)


async def test_cancelling_one_waiter_preserves_the_shared_read_for_the_other() -> None:
    cache: SingleFlightTtlCache[str, str] = SingleFlightTtlCache(name="test", max_entries=2, ttl_seconds=60)
    started, joined, release, finished = (asyncio.Event() for _ in range(4))
    loads = 0

    async def load() -> str:
        nonlocal loads
        loads += 1
        started.set()
        try:
            await release.wait()
            return "shared"
        finally:
            finished.set()

    async def join() -> str:
        joined.set()
        return await cache.get_or_load("query", load)

    first = asyncio.create_task(cache.get_or_load("query", load))
    await started.wait()
    second = asyncio.create_task(join())
    await joined.wait()
    try:
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert not finished.is_set()
        release.set()
        assert await second == "shared"
        assert await cache.get_or_load("query", load) == "shared"
        assert loads == 1
    finally:
        release.set()
        await asyncio.gather(first, second, return_exceptions=True)
