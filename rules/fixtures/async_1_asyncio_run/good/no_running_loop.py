# path: agentflow_core/utils/example_pool.py
import asyncio


async def close(client) -> None: ...


def close_sync(client, schedule) -> None:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(close(client))
        return
    schedule(close(client))
