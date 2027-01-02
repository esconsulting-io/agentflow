"""Service contract shared by REST and MCP. Fail closed until storage is wired."""

from agentflow_core.decision_requests.errors import DecisionInboxDisabled
from agentflow_core.decision_requests.models import CreateDecision, Decision, DecisionFilter, DecisionPage, InboxContext
from agentflow_core.models.question_models import QuestionAnswer

__all__ = [
    "answer_decision",
    "create_decision",
    "get_decision",
    "list_decisions",
    "withdraw_decision",
]


async def create_decision(ctx: InboxContext, payload: CreateDecision) -> tuple[Decision, bool]:
    """Return the decision and whether this call created it."""
    del ctx, payload
    raise DecisionInboxDisabled


async def list_decisions(
    ctx: InboxContext, *, status: DecisionFilter = "pending", limit: int = 50, cursor: str | None = None
) -> DecisionPage:
    del ctx, status, limit, cursor
    raise DecisionInboxDisabled


async def get_decision(ctx: InboxContext, decision_id: str) -> Decision:
    del ctx, decision_id
    raise DecisionInboxDisabled


async def answer_decision(ctx: InboxContext, decision_id: str, answers: dict[str, QuestionAnswer]) -> Decision:
    """An explicit empty answer map skips the decision."""
    del ctx, decision_id, answers
    raise DecisionInboxDisabled


async def withdraw_decision(ctx: InboxContext, decision_id: str) -> Decision:
    del ctx, decision_id
    raise DecisionInboxDisabled
