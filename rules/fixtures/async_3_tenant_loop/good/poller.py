# path: agentflow_core/workers/example_worker.py
from agentflow_core.database.connection import tenant_context
from agentflow_core.workers.supervision import PerTenantPoller, run_per_tenant_poller


async def poll_tenant(tenant: str) -> int:
    async with tenant_context(tenant):
        return 0


async def run_example_worker(tenant_names) -> None:
    spec = PerTenantPoller(
        name="workers.example",
        poll=poll_tenant,
        interval_seconds=30,
        tenant_timeout_seconds=10,
        concurrency=4,
        bind_tenant_context=False,
    )
    await run_per_tenant_poller(spec, tenant_names)
