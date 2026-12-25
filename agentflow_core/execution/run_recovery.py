"""Settle abandoned runs and wake committed terminal callbacks after a takeover."""

from datetime import timedelta

from agentflow_core.database.base import (
    CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES,
    CONVERSATION_RUN_TERMINAL_STATUSES,
    ConversationRunData,
)
from agentflow_core.database.connection import get_database
from agentflow_core.execution.root_turn_authority import detached_root_turn
from agentflow_core.execution.run_callback_delivery import enqueue_run_completion_callback
from agentflow_core.execution.run_writes import conversation_run_store
from agentflow_core.execution_contract import TERMINAL_OUTCOME_INCOMPLETE
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.datetime_utils import utc_now_aware

logger = get_logger()


# How long an in-flight run may go without a liveness stamp before recovery
# treats it as abandoned. This is *not* a run duration budget: a live run
# refreshes ``updated_at`` every ``CONVERSATION_RUN_FRESHNESS_INTERVAL`` (60s)
# for as long as it executes, so a legitimately long run is never stale. The
# window is a multiple of that heartbeat, so tripping it means the owning
# process stopped stamping entirely — it crashed, was cancelled mid-shutdown,
# or lost its host.
STALE_CONVERSATION_RUN_AFTER = timedelta(minutes=15)

# Both orphan recovery paths — the targeted compare-and-set and the bulk sweep —
# write the same shape, so a recovered run is indistinguishable by whichever
# noticed it first.
ORPHANED_RUN_ERROR_INFO = {
    "error_type": "OrphanedConversationRun",
    "error_message": "Conversation run lost its owner before it settled.",
    "terminal_outcome": TERMINAL_OUTCOME_INCOMPLETE,
    "recovered": True,
}


async def notify_run_terminal(settled: ConversationRunData | None) -> None:
    """Wake an already-committed callback delivery, or bridge an older registration.

    PostgreSQL's terminal CAS commits the callback outbox intent atomically, so this optional low-latency wake
    may fail without losing a modern delivery. Legacy Redis registrations keep their post-commit limitation.
    """
    if settled is None or settled.status not in CONVERSATION_RUN_TERMINAL_STATUSES:
        return

    try:
        await enqueue_run_completion_callback(
            run_id=settled.id,
            conversation_id=settled.conversation_id,
            message_id=settled.message_id,
            run_status=settled.status,
        )
    except Exception:  # noqa: BLE001 — a lost notification must not fail the run it describes
        logger.warning(
            f"Failed to queue completion callback for run {settled.id}",
            event="run_callback.enqueue_failed",
            data={"run_id": settled.id, "conversation_id": settled.conversation_id},
            exc_info=True,
        )


async def reap_orphaned_run(run: ConversationRunData) -> ConversationRunData | None:
    """Fail one in-flight run that no live root-turn owner can still settle.

    Takeover, admission and stream stale detection all settle through this
    targeted path; ``sweep_orphaned_runs`` applies the same predicate in bulk.
    """
    db = await get_database()
    with detached_root_turn():
        settled = await conversation_run_store(db).fail_orphaned_conversation_run(
            run.id,
            expected_status=run.status,
            expected_updated_at=run.updated_at,
            stale_before=utc_now_aware() - STALE_CONVERSATION_RUN_AFTER,
            error_info=dict(ORPHANED_RUN_ERROR_INFO),
        )
        await notify_run_terminal(settled)
    return settled


async def reap_orphaned_runs(conversation_id: str) -> list[ConversationRunData]:
    """Reap every orphaned in-flight run on a conversation."""
    runs = await conversation_run_store(await get_database()).list_conversation_runs(
        conversation_id,
        statuses=tuple(CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES),
        limit=None,
    )
    reaped: list[ConversationRunData] = []
    for run in runs:
        settled = await reap_orphaned_run(run)
        if settled is not None:
            reaped.append(settled)
    return reaped
