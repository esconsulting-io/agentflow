"""Bounded retention deletes (rulebook DATA-7).

A reaper that deletes everything past its window in one statement holds locks and builds WAL in proportion to the
backlog, which after an outage or on first deploy is the whole table. :func:`reap_in_batches` runs a caller-supplied
batch delete repeatedly, each batch in its own transaction, until a batch comes back short or the run limit is hit.
The next scheduled run picks up any backlog, and ``backlog_may_remain`` says when one may be left.

The batch delete takes ``limit`` and returns how many rows it deleted. Write it as a CTE that selects at most
``limit`` keys, so concurrent replicas skip each other's rows::

    WITH expired AS (
        SELECT id FROM <table> WHERE <clock> < :cutoff ORDER BY <clock>, id LIMIT :limit FOR UPDATE SKIP LOCKED
    )
    DELETE FROM <table> t USING expired e WHERE t.id = e.id
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ReapResult:
    deleted: int
    batches: int
    backlog_may_remain: bool


async def reap_in_batches(
    delete_batch: Callable[[int], Awaitable[int]], *, batch_size: int, run_limit: int
) -> ReapResult:
    """Call ``delete_batch(limit)`` until it deletes fewer than ``limit`` rows or ``run_limit`` rows are gone."""
    if batch_size <= 0 or run_limit <= 0:
        raise ValueError("batch_size and run_limit must be positive")
    deleted = 0
    batches = 0
    while deleted < run_limit:
        requested = min(batch_size, run_limit - deleted)
        removed = await delete_batch(requested)
        if removed < 0 or removed > requested:
            raise RuntimeError(f"A reaper batch reported {removed} rows for a limit of {requested}.")
        batches += 1
        deleted += removed
        if removed < requested:
            return ReapResult(deleted=deleted, batches=batches, backlog_may_remain=False)
    return ReapResult(deleted=deleted, batches=batches, backlog_may_remain=True)
