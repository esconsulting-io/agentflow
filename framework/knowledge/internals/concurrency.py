"""
Bounded concurrent gather utility.

Drop-in replacement for asyncio.gather that limits concurrency via semaphore.
Adapted from Graphiti (Zep) — prevents unbounded fan-out to APIs/databases.
"""

import asyncio
from collections.abc import Coroutine
from typing import Any

from config.settings import settings

DEFAULT_CONCURRENCY = settings.SEMAPHORE_LIMIT


async def semaphore_gather(
    *coroutines: Coroutine,
    max_concurrent: int | None = None,
) -> list[Any]:
    """Run coroutines concurrently with a bounded concurrency limit.

    Drop-in replacement for ``asyncio.gather()`` that wraps each coroutine
    with a semaphore. Prevents unbounded fan-out to external APIs/databases.

    Args:
        *coroutines: Coroutines to execute
        max_concurrent: Max concurrent tasks (default: SEMAPHORE_LIMIT env or 10)

    Returns:
        List of results in the same order as the input coroutines
    """
    limit = DEFAULT_CONCURRENCY if max_concurrent is None else max_concurrent
    if type(limit) is not int or limit <= 0:
        for coroutine in coroutines:
            coroutine.close()
        raise ValueError("max_concurrent must be a positive integer")

    pending = list(coroutines)
    results: list[Any] = [None] * len(pending)
    active: dict[asyncio.Task[Any], int] = {}
    failures: list[tuple[int, BaseException]] = []
    next_index = 0

    def admit() -> None:
        nonlocal next_index
        while not failures and next_index < len(pending) and len(active) < limit:
            task = asyncio.create_task(pending[next_index])
            active[task] = next_index
            next_index += 1

    admit()
    try:
        while active:
            done, _ = await asyncio.wait(active, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                index = active.pop(task)
                try:
                    results[index] = task.result()
                except BaseException as exc:  # noqa: BLE001 - settle active siblings before preserving the failure
                    failures.append((index, exc))
            admit()
    except BaseException:
        for task in active:
            task.cancel()
        if active:
            await asyncio.gather(*active, return_exceptions=True)
        raise
    finally:
        for coroutine in pending[next_index:]:
            coroutine.close()

    if failures:
        raise min(failures, key=lambda item: item[0])[1]
    return results
