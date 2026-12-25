# path: agentflow_core/storage/s3_service.py
import asyncio


async def upload(client, body) -> None:
    await asyncio.to_thread(client.put_object, body)  # expect: ASYNC-1/default-executor
