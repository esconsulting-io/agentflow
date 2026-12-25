# path: agentflow_core/streaming/rules_fixture.py
import contextlib

from agentflow_core.utils.async_tasks import cancel_and_drain


async def close(pump_task, source):
    await cancel_and_drain([pump_task])
    with contextlib.suppress(Exception):
        await source.aclose()
