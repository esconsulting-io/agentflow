"""Personal decision inbox HTTP operations."""

from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request, Response, Security
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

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
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal


class _DecisionRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            if not settings.DECISION_INBOX_ENABLED:
                disabled = DecisionInboxDisabled()
                raise ApiError(disabled.status_code, disabled.code, disabled.code.description)
            try:
                response = await handler(request)
            except RequestValidationError:
                # Field locations include user-supplied map keys and extra fields.
                code = ErrorCode.DECISION_REQUEST_INVALID
                status = 400 if self.endpoint is answer_decision else 422
                raise ApiError(status, code, code.description) from None
            except DecisionError as exc:
                raise ApiError(exc.status_code, exc.code, exc.code.description) from None
            response.headers["Cache-Control"] = "no-store"
            return response

        return handle


router = APIRouter(
    prefix="/decision-requests",
    tags=["decision-requests"],
    route_class=_DecisionRoute,
    responses=api_error_responses(400, 401, 403, 404, 503),
)
_actor = authorize(HUMAN_USER, principal=Security(get_current_principal, scopes=[MACHINE_AGENT_CHAT_SCOPE]))


async def _context(principal: Annotated[AuthenticatedPrincipal, _actor]) -> InboxContext:
    return InboxContext(
        tenant=principal.tenant_name, principal=principal, connection_id=None, client_id=principal.auth0_client_id
    )


Context = Annotated[InboxContext, Depends(_context)]
DecisionId = Annotated[str, Path(description="Canonical decision UUID", min_length=36, max_length=36)]


@router.get("", response_model=DecisionPage)
async def list_decisions(
    ctx: Context,
    status: Annotated[DecisionFilter, Query()] = "pending",
    limit: Annotated[int, Query(ge=1, le=service.MAX_PAGE)] = 50,
    cursor: Annotated[str | None, Query(max_length=4096)] = None,
) -> DecisionPage:
    """List pending decisions oldest first, or closed and full history newest first."""
    return await service.list_decisions(ctx, status=status, limit=limit, cursor=cursor)


@router.post(
    "",
    response_model=Decision,
    status_code=201,
    responses={200: {"model": Decision, "description": "Idempotent replay"}, **api_error_responses(409, 429)},
)
async def create_decision(ctx: Context, payload: CreateDecision, response: Response) -> Decision:
    """Ask the current user to choose an option or type an answer."""
    decision, created = await service.create_decision(ctx, payload)
    if not created:
        response.status_code = 200
    return decision


@router.get("/{decision_id}", response_model=Decision)
async def get_decision(ctx: Context, decision_id: DecisionId) -> Decision:
    """Read one of the current user's decisions and its answer, if available."""
    return await service.get_decision(ctx, decision_id)


@router.post("/{decision_id}/answer", response_model=Decision, responses=api_error_responses(409))
async def answer_decision(ctx: Context, decision_id: DecisionId, payload: AnswerDecision) -> Decision:
    """Answer a waiting decision. Send an empty object to skip. An answer never approves a tool."""
    return await service.answer_decision(ctx, decision_id, payload.answers)


@router.post("/{decision_id}/withdraw", response_model=Decision, responses=api_error_responses(409))
async def withdraw_decision(ctx: Context, decision_id: DecisionId) -> Decision:
    """Withdraw a pending external request."""
    return await service.withdraw_decision(ctx, decision_id)
