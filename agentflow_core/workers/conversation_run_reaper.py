"""Background worker that terminalises abandoned conversation runs per tenant.

``app.lifespan._run_conversation_run_reaper`` calls ``poll_tenant`` once per initialised tenant per tick.

Why this exists as a sweep rather than a read-time repair: a run row only
advances to a terminal status because the process executing it says so. When
that process dies — cancelled past its shutdown drain, OOM-killed, or its host
lost — the row is left in ``queued``/``running`` with nothing scheduled to
correct it. Every other recovery site is lazy: it heals a run only when
something happens to read that specific run. Conversations nobody reads, which
is the normal case for automated callers, therefore stay wedged forever, and an
automated client polling for a result waits out its entire retry budget against
a run that is never coming back.

The staleness test is a missed-heartbeat test, not a duration test. A live run
refreshes ``updated_at`` on a timer for as long as it executes, so a
legitimately long agent run is never swept; only one that stopped stamping is.
See ``framework.conversation_management.conversation_service.STALE_CONVERSATION_RUN_AFTER``.
"""

from __future__ import annotations

from agentflow_core.conversation_management.conversation_service import ORPHANED_RUN_SWEEP_LIMIT, ConversationService
from agentflow_core.database.connection import tenant_context
from agentflow_core.database.conversation_stream_notifications import notify_conversation_stream_changed
from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()


async def poll_tenant(tenant: str, *, limit: int = ORPHANED_RUN_SWEEP_LIMIT) -> int:
    """Sweep abandoned in-flight runs for a single tenant.

    Returns the number of conversations woken. Notifying is best-effort per
    conversation: a failed notification only costs a live viewer its immediate
    refresh, and must not abandon the rest of the sweep, whose durable work has
    already committed.
    """
    async with tenant_context(tenant):
        conversation_ids = await ConversationService.sweep_orphaned_runs(limit=limit)
        if not conversation_ids:
            return 0

        logger.warning(
            f"Reaped orphaned conversation run(s) across {len(conversation_ids)} conversation(s) for tenant {tenant}",
            event="conversation.run.reaped",
            data={"tenant": tenant, "conversation_count": len(conversation_ids)},
        )
        for conversation_id in conversation_ids:
            try:
                await notify_conversation_stream_changed(conversation_id, tenant_id=tenant)
            except Exception:  # noqa: BLE001 — a missed stream wake must not stop the sweep
                logger.warning(
                    f"Failed to notify conversation stream {conversation_id} after stale-run recovery",
                    event="conversation.run.reaped_notify_failed",
                    data={"tenant": tenant, "conversation_id": conversation_id},
                    exc_info=True,
                )
        return len(conversation_ids)
