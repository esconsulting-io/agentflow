# path: agentflow_core/workers/example_worker.py
import asyncio

from agentflow_core.database.connection import tenant_context


async def sweep_all(tenant_names, sweep) -> None:
    for tenant in tenant_names():
        async with tenant_context(tenant):  # expect: ASYNC-3/tenant-loop
            await sweep()


async def sweep_inline(tenant_names, sweep) -> None:
    await asyncio.gather(*(sweep(tenant_context(tenant)) for tenant in tenant_names()))  # expect: ASYNC-3/tenant-loop
