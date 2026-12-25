# path: agentflow_core/streaming/rules_fixture.py
import contextlib


async def close(pump_task):
    pump_task.cancel()
    with contextlib.suppress(BaseException):  # expect: ASYNC-2/suppressed-cancellation
        await pump_task
