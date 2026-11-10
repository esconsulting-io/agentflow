"""Background worker that drains the ``persistence_outbox`` table per tenant.

``app.lifespan._run_outbox_worker`` calls ``poll_tenant`` once per initialised tenant per tick. The logic lives
in ``framework.services.outbox_service.drain_outbox`` (claim-apply-delete with ``FOR UPDATE SKIP LOCKED``) and the
handler registrations in ``framework.services.outbox_handlers``.
"""

from __future__ import annotations

from framework.database.connection import tenant_context
from framework.logging.enhanced_logger import get_logger

# Importing the handlers module registers the core outbox handlers. App-owned handlers, such as Slack HTTP
# callbacks, are registered by the lifespan worker before polling begins.
from framework.services import outbox_handlers  # noqa: F401 — side-effect import
from framework.services.outbox_service import drain_outbox

logger = get_logger()


async def poll_tenant(tenant: str, *, batch_limit: int = 100) -> int:
    """Drain up to ``batch_limit`` outbox rows for a single tenant.

    Returns the number of rows successfully applied.
    """
    async with tenant_context(tenant):
        processed = await drain_outbox(limit=batch_limit)
    if processed:
        logger.info(
            f"Outbox drained {processed} rows for tenant {tenant}",
            event="outbox.worker.drained",
            data={"tenant": tenant, "processed": processed},
        )
    return processed


__all__ = ["poll_tenant"]
