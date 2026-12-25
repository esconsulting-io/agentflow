"""Guards for hidden goal follow-up runs."""

from __future__ import annotations

from datetime import timedelta

from agentflow_core.config.settings import settings
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database import clock as database_clock
from agentflow_core.database.base import CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES, ConversationRunData
from agentflow_core.goal_runs.goal_service import GoalService
from agentflow_core.goals.models import GoalCheckpoint, GoalSnapshot
from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()

_BUDGET_ACTOR_ID = "goal_turn_budget"


class GoalBackgroundRunInFlightError(RuntimeError):
    """Raised when a hidden goal run would overlap another active conversation run."""

    def __init__(self, *, conversation_id: str, active_run: ConversationRunData) -> None:
        self.conversation_id = conversation_id
        self.active_run_id = active_run.id
        self.active_root_call_id = active_run.root_call_id
        super().__init__(
            f"Conversation {conversation_id} already has in-flight run {active_run.id}; defer goal follow-up."
        )


async def ensure_goal_background_run_slot(*, conversation_id: str, root_call_id: str) -> None:
    """Reject hidden goal work while another root run is still active."""
    runs = await ConversationService.list_runs(
        conversation_id,
        statuses=tuple(CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES),
    )
    for active_run in runs:
        if active_run.root_call_id != root_call_id:
            raise GoalBackgroundRunInFlightError(conversation_id=conversation_id, active_run=active_run)


async def enforce_goal_background_turn_budget(
    snapshot: GoalSnapshot,
    *,
    root_call_id: str,
    seed_part_id: str | None = None,
) -> GoalSnapshot | None:
    """Return a waiting checkpoint when a hidden turn would exceed either limit."""
    counts = await ConversationService.count_goal_background_turns(
        snapshot.goal.conversation_id,
        since=await database_clock.utc_now() - timedelta(hours=24),
        exclude_root_call_id=root_call_id,
        exclude_seed_part_id=seed_part_id,
    )
    daily_count = counts["daily_count"]
    total_count = counts["total_count"]
    if (
        daily_count < settings.GOAL_MAX_BACKGROUND_TURNS_PER_DAY
        and total_count < settings.GOAL_MAX_BACKGROUND_TURNS_TOTAL
    ):
        return

    if daily_count >= settings.GOAL_MAX_BACKGROUND_TURNS_PER_DAY:
        status_message = (
            f"This goal hit its automatic work limit ({daily_count} background steps today). "
            "Review the timeline and send a message to continue."
        )
    else:
        status_message = (
            f"This goal hit its lifetime automatic work limit ({total_count} background steps). "
            "Review the timeline and send a message to continue."
        )

    logger.info(
        "Goal background-turn budget exhausted",
        event="goal_turn_budget_exhausted",
        data={
            "goal_id": snapshot.goal.id,
            "daily_count": daily_count,
            "total_count": total_count,
        },
    )
    return await GoalService.record_checkpoint(
        snapshot.goal.id,
        GoalCheckpoint(
            expected_version=snapshot.goal.version,
            outcome="ask_user",
            actor_type="system",
            actor_id=_BUDGET_ACTOR_ID,
            summary="Automatic goal work limit reached.",
            status_message=status_message,
            idempotency_key=f"goal_turn_budget_exhausted:{root_call_id}",
            attention_marker_kind="needs_reply",
            metadata={
                "daily_count": daily_count,
                "total_count": total_count,
            },
        ),
    )
