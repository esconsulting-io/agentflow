import asyncio

from agentflow_core.utils.async_tasks import fire_and_forget


async def start(work) -> None:
    fire_and_forget(work(), description="warm cache")
    async with asyncio.TaskGroup() as group:
        group.create_task(work())
    task = asyncio.create_task(work())
    await task
