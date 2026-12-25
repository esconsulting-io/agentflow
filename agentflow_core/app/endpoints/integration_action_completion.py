"""Ready, retry and stop actions for a member's durable integration cards."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path
from pydantic import BaseModel, ConfigDict

from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.authorization import HUMAN_MEMBER, authorize
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.conversations.access_control_service import ConversationAccessDenied
from agentflow_core.database.connection import get_database
from agentflow_core.error_codes import ErrorCode
from agentflow_core.exceptions import ToolError
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.integrations.action_completion import (
    IntegrationActionConflict,
    IntegrationActionNotFound,
    _owned_request,
    _require_offered_entry,
    complete_integration_action,
    stop_integration_action,
)
from agentflow_core.integrations.retry import retry_integration_entry
from agentflow_core.mcp.errors import McpClientError, McpTokenRefreshError

router = APIRouter(tags=["integrations"])
CurrentUser = Annotated[AuthenticatedPrincipal, Depends(get_current_user)]
RequestId = Annotated[str, Path(pattern=r"^ia_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")]
EntryId = Annotated[str, Path(min_length=3, max_length=128)]
_MEMBER_ACTION_GATE = authorize(
    HUMAN_MEMBER, detail="Integration actions require a signed-in member", code=ErrorCode.INTEGRATION_ACTION_FORBIDDEN
)


class EmptyAction(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CompletionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["continuing", "resolved", "already_resolved", "connecting"]
    conversation_id: str
    root_call_id: str | None = None


class StopResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["stopped"] = "stopped"


@router.post(
    "/integration-actions/{request_id}/entries/{entry_id}/complete",
    response_model=CompletionResponse,
    responses=api_error_responses(403, 404, 409),
    dependencies=[_MEMBER_ACTION_GATE],
)
async def complete_action(
    request_id: RequestId, entry_id: EntryId, body: EmptyAction, current_user: CurrentUser
) -> CompletionResponse:
    del body
    try:
        result = await complete_integration_action(request_id=request_id, entry_id=entry_id, principal=current_user)
    except (IntegrationActionNotFound, ConversationAccessDenied) as exc:
        raise ApiError(404, ErrorCode.INTEGRATION_ACTION_NOT_FOUND, "Integration action request was not found") from exc
    except PermissionError as exc:
        raise ApiError(
            403, ErrorCode.INTEGRATION_ACTION_FORBIDDEN, "Integration actions require a signed-in member"
        ) from exc
    except IntegrationActionConflict as exc:
        raise ApiError(409, ErrorCode.INTEGRATION_ACTION_CONFLICT, str(exc)) from exc
    return CompletionResponse(
        status=result.status, conversation_id=result.conversation_id, root_call_id=result.root_call_id
    )


@router.post(
    "/integration-actions/{request_id}/stop",
    response_model=StopResponse,
    responses=api_error_responses(403, 404, 409),
    dependencies=[_MEMBER_ACTION_GATE],
)
async def stop_action(request_id: RequestId, body: EmptyAction, current_user: CurrentUser) -> StopResponse:
    del body
    try:
        await stop_integration_action(request_id=request_id, principal=current_user)
    except (IntegrationActionNotFound, ConversationAccessDenied) as exc:
        raise ApiError(404, ErrorCode.INTEGRATION_ACTION_NOT_FOUND, "Integration action request was not found") from exc
    except PermissionError as exc:
        raise ApiError(
            403, ErrorCode.INTEGRATION_ACTION_FORBIDDEN, "Integration actions require a signed-in member"
        ) from exc
    except IntegrationActionConflict as exc:
        raise ApiError(409, ErrorCode.INTEGRATION_ACTION_CONFLICT, str(exc)) from exc
    return StopResponse()


@router.post(
    "/integration-actions/{request_id}/entries/{entry_id}/actions/retry",
    response_model=CompletionResponse,
    responses=api_error_responses(403, 404, 409, 503),
    dependencies=[_MEMBER_ACTION_GATE],
)
async def retry_card_action(
    request_id: RequestId, entry_id: EntryId, body: EmptyAction, current_user: CurrentUser
) -> CompletionResponse:
    del body
    try:
        async with (await get_database()).async_session_factory() as session:
            record = await _owned_request(session, request_id, current_user)
            _require_offered_entry(record, entry_id)
            if record.dismissed_at is not None:
                raise IntegrationActionConflict("Integration action request was dismissed")
            agent_id = record.agent_id
        await retry_integration_entry(agent_id=agent_id, entry_id=entry_id, principal=current_user)
        result = await complete_integration_action(request_id=request_id, entry_id=entry_id, principal=current_user)
    except (IntegrationActionNotFound, ConversationAccessDenied) as exc:
        raise ApiError(404, ErrorCode.INTEGRATION_ACTION_NOT_FOUND, "Integration action request was not found") from exc
    except PermissionError as exc:
        raise ApiError(
            403, ErrorCode.INTEGRATION_ACTION_FORBIDDEN, "Integration actions require a signed-in member"
        ) from exc
    except IntegrationActionConflict as exc:
        raise ApiError(409, ErrorCode.INTEGRATION_ACTION_CONFLICT, str(exc)) from exc
    except (McpClientError, McpTokenRefreshError, ToolError, TimeoutError) as exc:
        raise ApiError(
            503, ErrorCode.INTEGRATION_HEALTH_CHECK_FAILED, "The integration is still unavailable. Retry later."
        ) from exc
    return CompletionResponse(
        status=result.status, conversation_id=result.conversation_id, root_call_id=result.root_call_id
    )


@router.post(
    "/agents/{agent_id}/integrations/{entry_id}:retry",
    response_model=dict[str, object],
    responses=api_error_responses(403, 404, 409, 503),
    dependencies=[
        authorize(HUMAN_MEMBER, detail="This agent is not available", code=ErrorCode.INTEGRATION_ACTION_FORBIDDEN)
    ],
)
async def retry_attention_action(
    agent_id: str, entry_id: EntryId, body: EmptyAction, current_user: CurrentUser
) -> dict[str, object]:
    del body
    try:
        state = await retry_integration_entry(agent_id=agent_id, entry_id=entry_id, principal=current_user)
    except PermissionError as exc:
        raise ApiError(403, ErrorCode.INTEGRATION_ACTION_FORBIDDEN, "This agent is not available") from exc
    except LookupError as exc:
        raise ApiError(404, ErrorCode.INTEGRATION_ACTION_NOT_FOUND, "Integration entry was not found") from exc
    except IntegrationActionConflict as exc:
        raise ApiError(409, ErrorCode.INTEGRATION_ACTION_CONFLICT, str(exc)) from exc
    except (McpClientError, McpTokenRefreshError, ToolError, TimeoutError) as exc:
        raise ApiError(
            503, ErrorCode.INTEGRATION_HEALTH_CHECK_FAILED, "The integration is still unavailable. Retry later."
        ) from exc
    return {"entries": [state.to_wire()]}
