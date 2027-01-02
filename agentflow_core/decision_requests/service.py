"""Service contract shared by REST and MCP. Fail closed until storage is wired."""

# ruff: noqa: ARG001 -- Public signatures must accept the complete call even when disabled.

from agentflow_core.decision_requests.errors import DecisionInboxDisabled
from agentflow_core.decision_requests.models import CreateDecision, Decision, DecisionFilter, DecisionPage, InboxContext
from agentflow_core.models.question_models import QuestionAnswer


async def create_decision(ctx: InboxContext, payload: CreateDecision) -> tuple[Decision, bool]:
    """Return the decision and whether this call created it."""
    raise DecisionInboxDisabled


async def list_decisions(
    ctx: InboxContext, *, status: DecisionFilter = "pending", limit: int = 50, cursor: str | None = None
) -> DecisionPage:
    raise DecisionInboxDisabled


async def get_decision(ctx: InboxContext, decision_id: str) -> Decision:
    raise DecisionInboxDisabled


async def answer_decision(ctx: InboxContext, decision_id: str, answers: dict[str, QuestionAnswer]) -> Decision:
    """An explicit empty answer map skips the decision."""
    raise DecisionInboxDisabled


async def withdraw_decision(ctx: InboxContext, decision_id: str) -> Decision:
    raise DecisionInboxDisabled
