"""
Bounded concurrent gather utility.

Drop-in replacement for asyncio.gather that limits concurrency via semaphore.
Adapted from Graphiti (Zep) — prevents unbounded fan-out to APIs/databases.
"""

import asyncio
import os
from collections.abc import Coroutine
from typing import Any

DEFAULT_CONCURRENCY = int(os.getenv("SEMAPHORE_LIMIT", "10"))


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
    limit = max_concurrent or DEFAULT_CONCURRENCY
    semaphore = asyncio.Semaphore(limit)

    async def _bounded(coro: Coroutine) -> Any:
        async with semaphore:
            return await coro

    return await asyncio.gather(*(_bounded(c) for c in coroutines))
