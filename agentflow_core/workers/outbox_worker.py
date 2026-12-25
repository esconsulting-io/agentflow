"""Background worker that drains the ``persistence_outbox`` table per tenant.

``app.lifespan._run_outbox_worker`` calls ``poll_tenant`` once per initialised tenant per tick. The logic lives
in ``framework.outbox_service.drain_outbox`` (claim-apply-delete with ``FOR UPDATE SKIP LOCKED``) and the
handler registrations in ``framework.workers.outbox_handlers``.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from typing import Final, NoReturn

from agentflow_core.database.connection import tenant_context
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.outbox_service import OutboxQueue, drain_outbox

# Importing the handlers module registers the core outbox handlers. App-owned handlers, such as Slack HTTP
# callbacks, are registered by the lifespan worker before polling begins.
from agentflow_core.workers import outbox_handlers  # noqa: F401 — side-effect import
from agentflow_core.workers.supervision import PerTenantPoller, run_per_tenant_poller

logger = get_logger()


async def poll_tenant(tenant: str, *, batch_limit: int = 100, queue: OutboxQueue = OutboxQueue.ALL) -> int:
    """Drain up to ``batch_limit`` outbox rows for a single tenant.

    Returns the number of rows successfully applied.
    """
    async with tenant_context(tenant):
        processed = await drain_outbox(limit=batch_limit, queue=queue)
    if processed:
        logger.info(
            f"Outbox drained {processed} rows for tenant {tenant}",
            event="outbox.worker.drained",
            data={"tenant": tenant, "processed": processed},
        )
    return processed


_FINANCIAL_TENANT_CONCURRENCY = 2
IDLE_POLL_SECONDS = 10


async def _poll_financial_projections(name: str) -> int:
    return await poll_tenant(name, queue=OutboxQueue.FINANCIAL_PROJECTIONS)


_FINANCIAL_PROJECTIONS: Final = PerTenantPoller(
    name="workers.financial_projection",
    poll=_poll_financial_projections,
    interval_seconds=IDLE_POLL_SECONDS,
    tenant_timeout_seconds=30,
    concurrency=_FINANCIAL_TENANT_CONCURRENCY,
    bind_tenant_context=False,
    drain_while_productive=True,
)


async def run_financial_projection_worker(tenant_names: Callable[[], Collection[str]]) -> NoReturn:
    """Project durable financial receipts without executing provider/callback jobs.

    This lane is owned by financial-only and full-worker compositions alike.
    Existing atomic outbox claims coordinate competing consumers. It does not
    share a transaction or scheduling cadence with settlement or reconciliation.
    """
    await run_per_tenant_poller(_FINANCIAL_PROJECTIONS, tenant_names)


__all__ = ["IDLE_POLL_SECONDS", "poll_tenant", "run_financial_projection_worker"]
