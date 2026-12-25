"""Lightweight spawned Redis workers for the tool-capacity integration proof.

Keep this module free of Tool/Agent imports so a new worker need not import the
whole application before it can report admission.
"""

from __future__ import annotations

import asyncio
from multiprocessing.connection import Connection
from uuid import uuid4

from redis.asyncio import Redis

from agentflow_core.config import settings
from agentflow_core.execution import tool_concurrency as capacity
from tests.fixtures.redis_scripts import RegisteredScriptRedis


class ObservedRedis(RegisteredScriptRedis):
    def __init__(self, client, on_wait):
        self.client = client
        self.on_wait = on_wait
        self.waiting_reported = False

    async def eval(self, script, *args):
        result = await self.client.eval(script, *args)
        if script == capacity._ACQUIRE and result == 0 and not self.waiting_reported:
            self.waiting_reported = True
            self.on_wait()
        return result


def slot_worker(
    url: str, tenant: str, root: str, limits: tuple[int, int], pipe: Connection, parallel_safe: bool = True
) -> None:
    """An independent worker process; observe real Redis replies without replacing admission."""

    async def run():
        settings.settings.TOOL_ROOT_CONCURRENCY_LIMIT, settings.settings.TOOL_TENANT_CONCURRENCY_LIMIT = limits
        settings.settings.REDIS_URL = url
        client = Redis.from_url(url, decode_responses=True)

        observed = ObservedRedis(client, lambda: pipe.send("waiting"))

        async def get_redis():
            return observed

        capacity.get_shared_redis = get_redis
        try:
            async with capacity.tool_operation_slot(
                tenant_id=tenant,
                root_call_id=root,
                call_id=str(uuid4()),
                tool_name="probe",
                cancellation_token=None,
                parallel_safe=parallel_safe,
            ):
                pipe.send("entered")
                assert await asyncio.to_thread(pipe.recv) == "release"
            pipe.send("released")
        except BaseException as exc:
            pipe.send(("failed", repr(exc)))
            raise
        finally:
            await client.aclose()
            pipe.close()

    asyncio.run(run())
