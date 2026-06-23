"""Background worker that drains the ``persistence_outbox`` table per tenant.

Started from ``app.lifespan._run_outbox_worker``; shape mirrors
``_run_batch_worker`` — one asyncio task per replica that iterates all
initialised tenants, sets ``set_current_tenant`` for each, and calls
``drain_outbox``.

Kept intentionally thin: the interesting logic lives in
``framework.services.outbox_service.drain_outbox`` (claim-apply-delete
with ``FOR UPDATE SKIP LOCKED``), and in the handler registrations in
``framework.services.outbox_handlers``.
"""

from __future__ import annotations

# Importing the default handlers module registers core outbox handlers at process
# start. App-owned handlers, such as Slack HTTP callbacks, are registered by the
# lifespan worker before polling begins.
from framework.database.connection import set_current_tenant
from framework.logging.enhanced_logger import get_logger
from framework.services import outbox_handlers  # noqa: F401 — side-effect import
from framework.services.outbox_service import drain_outbox

logger = get_logger()


async def poll_tenant(tenant: str, *, batch_limit: int = 100) -> int:
    """Drain up to ``batch_limit`` outbox rows for a single tenant.

    Returns the number of rows successfully applied. Wraps the
    ``drain_outbox`` call with explicit tenant-context set/reset so the
    DB engine resolution picks the right tenant database.
    """
    set_current_tenant(tenant)
    try:
        processed = await drain_outbox(limit=batch_limit)
        if processed:
            logger.info(
                f"Outbox drained {processed} rows for tenant {tenant}",
                event="outbox.worker.drained",
                data={"tenant": tenant, "processed": processed},
            )
        return processed
    finally:
        set_current_tenant(None)


__all__ = ["poll_tenant"]
