# path: agentflow_core/workers/supervision.py
from agentflow_core.database.connection import tenant_context


async def lane(pending, poll) -> None:
    for tenant in pending:
        async with tenant_context(tenant):
            await poll(tenant)
