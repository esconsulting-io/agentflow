"""Batched retention deletes stop on a short batch or at the run limit, and reject impossible batch counts."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import pytest

from agentflow_core.database.batched_reaper import ReapResult, reap_in_batches


def _backlog(rows: int) -> tuple[list[int], Callable[[int], Awaitable[int]]]:
    limits: list[int] = []
    remaining = [rows]

    async def delete_batch(limit: int) -> int:
        limits.append(limit)
        removed = min(limit, remaining[0])
        remaining[0] -= removed
        return removed

    return limits, delete_batch


@pytest.mark.asyncio
async def test_stops_on_a_short_batch() -> None:
    limits, delete_batch = _backlog(25)
    assert await reap_in_batches(delete_batch, batch_size=10, run_limit=100) == ReapResult(25, 3, False)
    assert limits == [10, 10, 10]


@pytest.mark.asyncio
async def test_stops_at_the_run_limit_and_signals_backlog() -> None:
    limits, delete_batch = _backlog(1000)
    assert await reap_in_batches(delete_batch, batch_size=10, run_limit=25) == ReapResult(25, 3, True)
    assert limits == [10, 10, 5]


@pytest.mark.asyncio
async def test_a_batch_that_overreports_is_an_error() -> None:
    async def delete_batch(limit: int) -> int:
        return limit + 1

    with pytest.raises(RuntimeError, match="reported 11 rows for a limit of 10"):
        await reap_in_batches(delete_batch, batch_size=10, run_limit=100)
