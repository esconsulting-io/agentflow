# path: agentflow_core/workers/example_worker.py
import asyncio


async def run_example_worker(poll) -> None:
    while True:  # expect: ASYNC-3/while-true
        await poll()
        await asyncio.sleep(30)
