# path: agentflow_core/teams/example_client.py
import asyncio


async def validate(validator, token) -> None:
    await asyncio.to_thread(lambda: asyncio.run(validator.validate(token)))  # expect: ASYNC-1/asyncio-run


def close_sync(client, close) -> None:
    try:
        client.flush()
    except RuntimeError:
        asyncio.run(close(client))  # expect: ASYNC-1/asyncio-run
