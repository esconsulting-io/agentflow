# path: agentflow_core/services/example_fan_out.py
import asyncio

from agentflow_core.utils.async_tasks import bounded_gather

LOAD_CONCURRENCY = 8
KINDS = ("agents", "tools")


async def fixed_pair(a, b):
    return await asyncio.gather(a(), b())  # literal awaitables: fixed by the code


async def helper(rows, load):
    return await bounded_gather(*(load(row) for row in rows), max_concurrent=LOAD_CONCURRENCY)


async def with_semaphore(rows, load):
    semaphore = asyncio.Semaphore(LOAD_CONCURRENCY)

    async def one(row):
        async with semaphore:
            return await load(row)

    return await asyncio.gather(*(one(row) for row in rows))


async def constant_input(load):
    return await asyncio.gather(*(load(kind) for kind in KINDS))


async def sorted_constant(load):
    kinds = sorted(KINDS)
    return await asyncio.gather(*(load(kind) for kind in kinds))


async def literal_input(load):
    return await asyncio.gather(*(load(kind) for kind in ("a", "b", "c")))


async def batched(rows, load):
    for offset in range(0, len(rows), LOAD_CONCURRENCY):
        batch = rows[offset : offset + LOAD_CONCURRENCY]
        await asyncio.gather(*(load(row) for row in batch))


async def lanes(spec, lane):
    count = min(spec.concurrency, 4)
    await asyncio.gather(*(lane() for _ in range(count)))


async def teardown(tasks_by_id):
    pending = [task for task in tasks_by_id.values() if not task.done()]
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


async def drain(owned_tasks):
    await asyncio.gather(*owned_tasks, return_exceptions=True)  # a parameter: tasks someone else owns
