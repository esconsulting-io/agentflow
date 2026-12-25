# path: agentflow_core/utils/async_tasks.py
import asyncio


async def bounded_gather(*coroutines, max_concurrent=None):
    active = [asyncio.create_task(coroutine) for coroutine in coroutines]
    return await asyncio.gather(*active)
