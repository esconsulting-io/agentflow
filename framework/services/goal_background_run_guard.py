"""Serialization guard for hidden goal follow-up runs."""

from __future__ import annotations

from framework.database.base import CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES, ConversationRunData
from framework.services.conversation_service import ConversationService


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
