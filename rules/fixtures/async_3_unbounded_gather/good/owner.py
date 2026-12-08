# path: framework/knowledge/internals/concurrency.py
import asyncio


async def semaphore_gather(*coroutines, max_concurrent=None):
    active = [asyncio.create_task(coroutine) for coroutine in coroutines]
    return await asyncio.gather(*active)
