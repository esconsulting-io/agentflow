import time


async def wait() -> None:
    time.sleep(1)  # expect: ASYNC-1/ASYNC
