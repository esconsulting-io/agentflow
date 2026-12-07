import asyncio


def sync_wrapper(coro):
    return asyncio.run(coro)  # expect: ASYNC-1/asyncio-run
