"""Guards for hidden follow-up runs."""

from __future__ import annotations

from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES, ConversationRunData
from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()


class BackgroundRunInFlightError(RuntimeError):
    """Raised when a hidden run would overlap another active conversation run."""

    def __init__(self, *, conversation_id: str, active_run: ConversationRunData) -> None:
        self.conversation_id = conversation_id
        self.active_run_id = active_run.id
        self.active_root_call_id = active_run.root_call_id
        super().__init__(f"Conversation {conversation_id} already has in-flight run {active_run.id}; defer follow-up.")


async def ensure_background_run_slot(*, conversation_id: str, root_call_id: str) -> None:
    """Reject hidden work while another root run is still active."""
    runs = await ConversationService.list_runs(
        conversation_id,
        statuses=tuple(CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES),
    )
    for active_run in runs:
        if active_run.root_call_id != root_call_id:
            raise BackgroundRunInFlightError(conversation_id=conversation_id, active_run=active_run)
