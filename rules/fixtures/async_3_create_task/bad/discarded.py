import asyncio


async def start(work) -> None:
    asyncio.create_task(work())  # expect: ASYNC-3/create-task
    asyncio.get_running_loop().create_task(work())  # expect: ASYNC-3/create-task
