# path: agentflow_core/tools/example_ticker.py
import asyncio


async def tick(emit) -> None:
    while True:  # expect: ASYNC-3/while-true
        await asyncio.sleep(1)
        emit()
