# path: agentflow_core/storage/bucket_lifecycle.py
import asyncio

from agentflow_core.utils.timeout_utils import run_with_timeout


async def upload(client, body) -> None:
    await asyncio.to_thread(client.put_object, body)  # expect: ASYNC-1/default-executor


async def head(client) -> None:
    await run_with_timeout(client.head_object, wrap_errors=False)  # expect: ASYNC-1/default-executor


async def delete(client) -> None:
    await asyncio.get_running_loop().run_in_executor(None, client.delete_object)  # expect: ASYNC-1/default-executor
