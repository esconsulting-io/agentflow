# path: agentflow_core/rules_fixture.py
import asyncio


async def persist(payload):
    try:
        await save(payload)
    except asyncio.CancelledError:
        await await_cancellation_safe(save_partial(payload))
        raise
    except ValueError as exc:
        log(exc)


async def cleanup(payload):
    try:
        await save(payload)
    except BaseException:
        await release(payload)
        raise


async def mixed_but_reraised(payload):
    try:
        await save(payload)
    except (asyncio.CancelledError, ValueError) as exc:
        if isinstance(exc, asyncio.CancelledError):
            raise
        log(exc)
