"""Personal decision inbox HTTP operations."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Response, Security

from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.authorization import HUMAN_USER, authorize
from agentflow_core.app.endpoints.principal_guards import MACHINE_AGENT_CHAT_SCOPE
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.config.settings import settings
from agentflow_core.decision_requests import service
from agentflow_core.decision_requests.errors import DecisionError, DecisionInboxDisabled
from agentflow_core.decision_requests.models import (
    AnswerDecision,
    CreateDecision,
    Decision,
    DecisionFilter,
    DecisionPage,
    InboxContext,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal


def _require_enabled() -> None:
    if not settings.DECISION_INBOX_ENABLED:
        disabled = DecisionInboxDisabled()
        raise ApiError(disabled.status_code, disabled.code, disabled.message)


router = APIRouter(
    prefix="/decision-requests",
    tags=["decision-requests"],
    dependencies=[Depends(_require_enabled)],
    responses=api_error_responses(400, 401, 403, 404),
)
_actor = authorize(HUMAN_USER, principal=Security(get_current_principal, scopes=[MACHINE_AGENT_CHAT_SCOPE]))


async def _context(principal: Annotated[AuthenticatedPrincipal, _actor]) -> InboxContext:
    return InboxContext(
        tenant=principal.tenant_name, principal=principal, connection_id=None, client_id=principal.auth0_client_id
    )


Context = Annotated[InboxContext, Depends(_context)]
DecisionId = Annotated[str, Path(description="Canonical decision UUID", min_length=36, max_length=36)]


@contextmanager
def _errors() -> Iterator[None]:
    try:
        yield
    except DecisionError as exc:
        raise ApiError(exc.status_code, exc.code, exc.message) from None


@router.get("", response_model=DecisionPage)
async def list_decisions(
    ctx: Context,
    status: Annotated[DecisionFilter, Query()] = "pending",
    limit: Annotated[int, Query(ge=1, le=service.MAX_PAGE)] = 50,
    cursor: Annotated[str | None, Query(max_length=4096)] = None,
) -> DecisionPage:
    """List pending decisions oldest first, or closed and full history newest first."""
    with _errors():
        return await service.list_decisions(ctx, status=status, limit=limit, cursor=cursor)


@router.post(
    "",
    response_model=Decision,
    status_code=201,
    responses={200: {"model": Decision, "description": "Idempotent replay"}, **api_error_responses(409, 429)},
)
async def create_decision(ctx: Context, payload: CreateDecision, response: Response) -> Decision:
    """Ask the current user to choose an option or type an answer."""
    with _errors():
        decision, created = await service.create_decision(ctx, payload)
    if not created:
        response.status_code = 200
    return decision


@router.get("/{decision_id}", response_model=Decision)
async def get_decision(ctx: Context, decision_id: DecisionId) -> Decision:
    with _errors():
        return await service.get_decision(ctx, decision_id)


@router.post("/{decision_id}/answer", response_model=Decision, responses=api_error_responses(409))
async def answer_decision(ctx: Context, decision_id: DecisionId, payload: AnswerDecision) -> Decision:
    """Answer a waiting decision. Send an empty object to skip. An answer never approves a tool."""
    with _errors():
        return await service.answer_decision(ctx, decision_id, payload.answers)


@router.post("/{decision_id}/withdraw", response_model=Decision, responses=api_error_responses(409))
async def withdraw_decision(ctx: Context, decision_id: DecisionId) -> Decision:
    """Withdraw a pending external request."""
    with _errors():
        return await service.withdraw_decision(ctx, decision_id)
