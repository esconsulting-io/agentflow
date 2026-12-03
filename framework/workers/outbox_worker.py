"""Background worker that drains the ``persistence_outbox`` table per tenant.

``app.lifespan._run_outbox_worker`` calls ``poll_tenant`` once per initialised tenant per tick. The logic lives
in ``framework.services.outbox_service.drain_outbox`` (claim-apply-delete with ``FOR UPDATE SKIP LOCKED``) and the
handler registrations in ``framework.services.outbox_handlers``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection

from framework.database.connection import tenant_context
from framework.logging.enhanced_logger import get_logger

# Importing the handlers module registers the core outbox handlers. App-owned handlers, such as Slack HTTP
# callbacks, are registered by the lifespan worker before polling begins.
from framework.services import outbox_handlers  # noqa: F401 — side-effect import
from framework.services.outbox_service import OutboxQueue, drain_outbox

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


async def run_financial_projection_worker(tenant_names: Callable[[], Collection[str]]) -> None:
    """Project durable financial receipts without executing provider/callback jobs.

    This lane is owned by financial-only and full-worker compositions alike.
    Existing atomic outbox claims coordinate competing consumers. It does not
    share a transaction or scheduling cadence with settlement or reconciliation.
    """
    while True:
        names = sorted(tenant_names())
        processed = 0
        for start in range(0, len(names), _FINANCIAL_TENANT_CONCURRENCY):

            async def project(name: str) -> int:
                try:
                    async with asyncio.timeout(30):
                        return await poll_tenant(name, queue=OutboxQueue.FINANCIAL_PROJECTIONS)
                except Exception:
                    logger.error("Financial receipt projection failed", data={"tenant": name}, exc_info=True)
                    return 0

            processed += sum(
                await asyncio.gather(*(project(name) for name in names[start : start + _FINANCIAL_TENANT_CONCURRENCY]))
            )
        await asyncio.sleep(0 if processed else IDLE_POLL_SECONDS)


__all__ = ["IDLE_POLL_SECONDS", "poll_tenant", "run_financial_projection_worker"]
