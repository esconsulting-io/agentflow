"""Authenticated evaluation entry points over the existing chat path."""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Depends, Path, Query
from fastapi.security import HTTPAuthorizationCredentials
from starlette.requests import Request as StarletteRequest

from app.endpoints.conversations import ConversationListResponse, ConversationSummary, _conversation_summary_payload
from app.endpoints.execution import _chat_with_agent_impl
from app.endpoints.execution_principal import get_execution_principal
from app.endpoints.principal_guards import require_user_principal
from app.endpoints.shared import BaseAgentRequest
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal, security
from app.middleware.tracing_middleware import REQUEST_RECEIVED_AT_SCOPE_KEY
from framework.database.base import EXPERIMENT_ORIGIN_TYPE
from framework.services.conversation_service import ConversationService

router = APIRouter(prefix="/evals", tags=["Evaluations"])


@router.post("/{id}/chat")
async def chat_with_agent_for_eval(
    request: BaseAgentRequest,
    http_request: StarletteRequest = None,  # type: ignore[assignment]
    id: str = Path(..., description="The agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> Any:
    """Run one user-authorized evaluation turn through the ordinary chat executor."""
    require_user_principal(
        current_user,
        detail="Evaluation chat requires a user principal.",
    )
    current_user = await get_execution_principal(http_request, current_user)
    return await _chat_with_agent_impl(
        request=request,
        id=id,
        current_user=current_user,
        credentials=credentials,
        experiment_id=str(uuid4()),
        request_started_at=(
            http_request.scope.get(REQUEST_RECEIVED_AT_SCOPE_KEY) if http_request is not None else None
        ),
    )


@router.get("", response_model=ConversationListResponse)
async def list_evaluation_conversations(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> ConversationListResponse:
    """List the caller's persisted evaluation conversations."""
    require_user_principal(
        current_user,
        detail="Evaluation conversations require a user principal.",
    )

    conversations, total = await asyncio.gather(
        ConversationService.list_conversations(
            user_id=current_user.user_id,
            viewer_user_id=current_user.user_id,
            origin_type=EXPERIMENT_ORIGIN_TYPE,
            limit=limit,
            offset=offset,
        ),
        ConversationService.count_conversations(
            user_id=current_user.user_id,
            viewer_user_id=current_user.user_id,
            origin_type=EXPERIMENT_ORIGIN_TYPE,
        ),
    )

    return ConversationListResponse(
        conversations=[ConversationSummary(**_conversation_summary_payload(item)) for item in conversations],
        total=total,
        limit=limit,
        offset=offset,
        has_more=offset + limit < total,
    )
