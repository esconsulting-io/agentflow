"""Prompt preparation limits are shared across requests, never across tenant DBs."""

import asyncio

import pytest

from framework.utils.prompt_read_budget import prompt_database_read, prompt_database_reads

pytestmark = pytest.mark.unit


class Database:
    pass


async def test_overlapping_builders_share_database_budget_and_cancelled_waiters_do_not_leak():
    db = Database()
    other_db = Database()
    release = asyncio.Event()
    saturated = asyncio.Event()
    active = 0
    peak = 0

    async def read():
        nonlocal active, peak
        with prompt_database_reads():
            async with prompt_database_read(db):
                active += 1
                peak = max(peak, active)
                if active == 4:
                    saturated.set()
                try:
                    await release.wait()
                finally:
                    active -= 1

    tasks = [asyncio.create_task(read()) for _ in range(12)]
    await asyncio.wait_for(saturated.wait(), 1)
    # A failed builder must reset activation in the caller. Non-prompt work
    # can still read while all four prompt slots are occupied.
    with pytest.raises(RuntimeError), prompt_database_reads():
        raise RuntimeError("builder failed")

    async def outside_read():
        async with prompt_database_read(db):
            assert active == 4

    await asyncio.wait_for(outside_read(), 1)
    with prompt_database_reads():
        async with prompt_database_read(other_db):
            assert active == 4
    tasks[-1].cancel()
    with pytest.raises(asyncio.CancelledError):
        await tasks[-1]
    tasks[0].cancel()
    with pytest.raises(asyncio.CancelledError):
        await tasks[0]
    release.set()
    await asyncio.gather(*tasks[1:-1])
    assert peak == 4
    assert active == 0
    # Failed holders and repeated waves must also release their permits.
    with prompt_database_reads(), pytest.raises(RuntimeError):
        async with prompt_database_read(db):
            raise RuntimeError("query failed")
    await asyncio.wait_for(asyncio.gather(*(read() for _ in range(8))), 1)
