# path: agentflow_core/rules_fixture.py
import asyncio


async def persist(payload):
    try:
        await save(payload)
    except (asyncio.CancelledError, ValueError) as exc:  # expect: ASYNC-2/cancelled-with-others
        log(exc)


async def convert(payload):
    try:
        await save(payload)
    except BaseException as exc:  # expect: ASYNC-2/cancelled-with-others
        raise RuntimeError("failed") from exc


async def anything(payload):
    try:
        await save(payload)
    except:  # noqa: E722  # expect: ASYNC-2/cancelled-with-others
        return None
