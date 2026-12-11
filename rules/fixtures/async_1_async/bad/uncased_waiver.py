import asyncio


async def wait(timeout):  # noqa: ASYNC109  # ASYNC-1: enforces a deadline  # expect: ASYNC-1/ASYNC
    await asyncio.wait_for(asyncio.sleep(1), timeout)
