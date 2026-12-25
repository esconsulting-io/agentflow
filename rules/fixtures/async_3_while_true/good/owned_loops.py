# path: agentflow_core/tools/example_ticker.py
from agentflow_core.utils.async_tasks import every


async def tick(emit) -> None:
    async for _tick in every(1):
        emit()


async def retry(attempt) -> object:
    while True:
        result = await attempt()
        if result is not None:
            return result


async def stream(next_event):
    while True:
        yield await next_event()
