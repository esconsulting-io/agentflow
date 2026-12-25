# path: agentflow_core/workers/example_worker.py
from agentflow_core.workers.supervision import PerTenantPoller, run_per_tenant_poller


async def run_example_worker(poll, tenant_names) -> None:
    spec = PerTenantPoller(
        name="workers.example", poll=poll, interval_seconds=30, tenant_timeout_seconds=10, concurrency=4
    )
    await run_per_tenant_poller(spec, tenant_names)


async def drain(queue) -> None:
    while not queue.empty():
        await queue.get()
