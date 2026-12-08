# path: framework/streaming/rules_fixture.py
import contextlib

from framework.utils.async_tasks import cancel_and_drain


async def close(pump_task, source):
    await cancel_and_drain([pump_task])
    with contextlib.suppress(Exception):
        await source.aclose()
