"""The tenant provisioning worker: one catalog page per pass, supervised (ASYNC-3, CQ-026).

Each pass provisions the queued tenants on one catalog page and awaits every provisioning run it starts to the end:
a pass has no deadline, because cutting a run off midway would leave a tenant half provisioned. The page size bounds
a pass instead. The cursor advances page by page and starts over after the last page.
"""

from __future__ import annotations

from typing import NoReturn

from agentflow_core.database.tenant_provisioning import TenantProvisioner
from agentflow_core.database.tenant_provisioning_jobs import process_provisioning_page
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.workers.supervision import run_periodic

logger = get_logger()

POLL_INTERVAL_SECONDS = 5


async def run_tenant_provisioning_worker() -> NoReturn:
    cursor = ""

    async def one_page() -> None:
        nonlocal cursor
        try:
            cursor = await process_provisioning_page(TenantProvisioner(), after=cursor) or ""
        except Exception as error:  # noqa: BLE001 - outages preserve queued GUCs for a subsequent catalog poll
            logger.error(
                "Provisioning catalog poll failed",
                event="tenant.provisioning.poll_failed",
                data={"error_type": type(error).__name__},
                exc_info=True,
            )

    await run_periodic(
        "workers.tenant_provisioning",
        one_page,
        interval_seconds=POLL_INTERVAL_SECONDS,
        timeout_seconds=None,
    )


if __name__ == "__main__":
    import asyncio

    from agentflow_core.config.settings import settings

    if not settings.AGENTFLOW_TENANT_PROVISIONING_WORKER_ENABLED:
        raise SystemExit("Explicitly enable AGENTFLOW_TENANT_PROVISIONING_WORKER_ENABLED for the operator worker")
    asyncio.run(run_tenant_provisioning_worker())
