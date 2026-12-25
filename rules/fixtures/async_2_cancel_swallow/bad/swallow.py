# path: agentflow_core/streaming/example_middleware.py
import asyncio


async def wait_for_timeout(seconds: float) -> None:
    try:
        await asyncio.sleep(seconds)
    except asyncio.CancelledError:  # expect: ASYNC-2/cancel-swallow
        return


async def cleanup_then_continue(step, cleanup) -> None:
    try:
        await step()
    except asyncio.CancelledError:  # expect: ASYNC-2/cancel-swallow
        await cleanup()


async def flag_only(step) -> bool:
    try:
        await step()
    except asyncio.CancelledError:  # expect: ASYNC-2/cancel-swallow
        return False
    return True
