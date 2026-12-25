# path: agentflow_core/services/example_fan_out.py
import asyncio


async def load_all(rows, load):
    return await asyncio.gather(*(load(row) for row in rows))  # expect: ASYNC-3/unbounded-gather


async def load_list(rows, load):
    return await asyncio.gather(*[load(row) for row in rows], return_exceptions=True)  # expect: ASYNC-3/unbounded-gather


async def start_tasks(rows, load):
    tasks = []
    for row in rows:
        tasks.append(asyncio.create_task(load(row)))
    return await asyncio.gather(*tasks)  # expect: ASYNC-3/unbounded-gather


async def by_key(rows, load):
    pending = {}
    for row in rows:
        pending[row.id] = asyncio.create_task(load(row))
    await asyncio.gather(*pending.values())  # expect: ASYNC-3/unbounded-gather


async def built_by_comprehension(rows, load):
    coros = [load(row) for row in rows if row.active]
    return await asyncio.gather(*coros)  # expect: ASYNC-3/unbounded-gather


async def re_yielded(rows, load):
    pending = [load(row) for row in rows]
    return await asyncio.gather(*(coro for coro in pending))  # expect: ASYNC-3/unbounded-gather
