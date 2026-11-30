"""Typed persisted-conversation turn operations over the canonical start owner."""

from typing import Annotated, Any, Literal, Self

from fastapi import Depends, HTTPException, Path, Security
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field, StrictStr, model_validator
from starlette.requests import Request

from app import agent_start_service
from app.api_errors import ApiError
from app.conversation_access import require_conversation_access
from app.endpoints.chat_preparation import validate_regenerate_target
from app.endpoints.detached_stream import agent_turn_http_response
from app.endpoints.execution import router
from app.endpoints.execution_principal import bind_selected_scope_partition
from app.endpoints.failed_turn_retry import restore_accepted_chat_input
from app.endpoints.principal_guards import MACHINE_AGENT_CHAT_SCOPE, require_user_or_scoped_machine_principal_any
from app.endpoints.shared import (
    AgentRuntimeOverrides,
    BaseAgentRequest,
    ClientSessionContext,
    ClientTimezone,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal, security
from framework.agent_request_options import validate_exact_non_empty_string
from framework.models.inline_prompt_block import InlinePromptBlock
from framework.services.conversation_service import ConversationService
from framework.services.failed_turn_retry import FailedTurnRetryRefused, load_accepted_chat_turn_target
from framework.streaming.run_contract import AGENT_CHAT_RESPONSES

_TURN_RESPONSES: dict[int | str, dict[str, Any]] = {**AGENT_CHAT_RESPONSES}


class StreamTurnDelivery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    mode: Literal["stream"]
    verbose: bool = False


class CompleteTurnDelivery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    mode: Literal["complete"]
    verbose: bool = False


class CallbackTurnDelivery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    mode: Literal["callback"]
    url: str
    secret: str
    verbose: bool = False


TurnDelivery = Annotated[StreamTurnDelivery | CompleteTurnDelivery | CallbackTurnDelivery, Field(discriminator="mode")]


def _delivery_fields(delivery: TurnDelivery) -> dict[str, Any]:
    values: dict[str, Any] = {"stream": delivery.mode == "stream", "verbose": delivery.verbose}
    if isinstance(delivery, CallbackTurnDelivery):
        values.update(callback_url=delivery.url, callback_secret=delivery.secret)
    return values


class TurnContent(BaseModel):
    """Visible input and its context; conversation creation and control are separate."""

    model_config = ConfigDict(extra="forbid", strict=True)
    message: str
    attachment_ids: list[str] | None = None
    context_refs: list[dict[str, Any]] | None = None
    prompt_blocks: list[InlinePromptBlock] | None = None
    prompt_block_removals: list[str] | None = None
    session_context: ClientSessionContext | None = None
    client_timezone: ClientTimezone | None = None


class ConversationTurnRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    message_id: StrictStr
    content: TurnContent
    delivery: TurnDelivery
    agent_id: StrictStr | None = None
    overrides: AgentRuntimeOverrides | None = None

    def to_chat_request(self, conversation_id: str) -> BaseAgentRequest:
        return BaseAgentRequest.model_validate(
            {
                **self.content.model_dump(exclude_unset=True),
                **(self.overrides.model_dump(exclude_unset=True) if self.overrides is not None else {}),
                **_delivery_fields(self.delivery),
                "conversation_id": conversation_id,
                "message_id": self.message_id,
            }
        )

    @model_validator(mode="after")
    def validate_input(self) -> Self:
        if self.agent_id is not None:
            validate_exact_non_empty_string(self.agent_id, "agent_id", required=True)
        self.to_chat_request("turn-request-validation")
        return self


class RegenerateTurnRequest(BaseModel):
    """Replace an accepted user turn, without resubmitting its content or controls."""

    model_config = ConfigDict(extra="forbid", strict=True)
    message_id: StrictStr
    delivery: TurnDelivery

    @model_validator(mode="after")
    def validate_input(self) -> Self:
        BaseAgentRequest.model_validate(
            {"message": "accepted turn", "message_id": self.message_id, **_delivery_fields(self.delivery)}
        )
        return self


def _require_turn_actor(principal: AuthenticatedPrincipal) -> None:
    require_user_or_scoped_machine_principal_any(
        principal,
        required_scopes=(MACHINE_AGENT_CHAT_SCOPE,),
        detail="Machine token is missing required scope for agent chat execution.",
    )


@router.post(
    "/conversations/{conversation_id}/turns",
    responses=_TURN_RESPONSES,
    dependencies=[Depends(bind_selected_scope_partition)],
)
async def start_conversation_turn(
    conversation_id: Annotated[str, Path(min_length=1, max_length=255)],
    request: ConversationTurnRequest,
    http_request: Request,
    current_user: Annotated[AuthenticatedPrincipal, Security(get_current_principal, scopes=[MACHINE_AGENT_CHAT_SCOPE])],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(security)],
) -> Any:
    """Start a new turn in an existing conversation under current admission policy."""
    _require_turn_actor(current_user)
    await require_conversation_access(conversation_id, current_user.user_id, required_access_level="editor")
    conversation = await ConversationService.get_conversation(conversation_id)
    if conversation is None:
        raise HTTPException(404, "Conversation not found")
    agent_id = request.agent_id if request.agent_id is not None else conversation.agent_id
    if agent_id is None:
        raise HTTPException(409, "The existing conversation has no root agent")
    return await agent_start_service.start_agent_chat(
        request=request.to_chat_request(conversation_id),
        id=agent_id,
        current_user=current_user,
        credentials=credentials,
        http_request=http_request,
        delivery=agent_turn_http_response,
    )


@router.post(
    "/conversations/{conversation_id}/turns/{message_id}/regenerate",
    responses=_TURN_RESPONSES,
    dependencies=[Depends(bind_selected_scope_partition)],
)
async def regenerate_conversation_turn(
    conversation_id: Annotated[str, Path(min_length=1, max_length=255)],
    message_id: Annotated[str, Path(min_length=1, max_length=255)],
    request: RegenerateTurnRequest,
    http_request: Request,
    current_user: Annotated[AuthenticatedPrincipal, Security(get_current_principal, scopes=[MACHINE_AGENT_CHAT_SCOPE])],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(security)],
) -> Any:
    """Answer accepted input afresh; current authority and tail-settlement rules still apply."""
    _require_turn_actor(current_user)
    await require_conversation_access(conversation_id, current_user.user_id, required_access_level="editor")
    if request.message_id == message_id:
        raise HTTPException(422, "Regeneration requires a fresh message_id")
    part = await validate_regenerate_target(message_id, conversation_id=conversation_id, is_new_conversation=False)
    try:
        target = await load_accepted_chat_turn_target(
            conversation_id=conversation_id, message_id=message_id, user_id=current_user.user_id
        )
        original = restore_accepted_chat_input(target, conversation_id=conversation_id, message_id=request.message_id)
        if original["message"] != part.content:
            raise FailedTurnRetryRefused(
                "accepted_input_unavailable", run_id=target.run_id, root_call_id=target.root_call_id
            )
        restored = BaseAgentRequest.model_validate(
            {
                **original,
                **_delivery_fields(request.delivery),
                "conversation_id": conversation_id,
                "message_id": request.message_id,
                "regenerate_after_user_part_id": message_id,
            }
        )
    except FailedTurnRetryRefused as exc:
        raise ApiError(
            403 if exc.reason == "not_callers_turn" else 409,
            "turn_regeneration_refused",
            "This accepted turn cannot be regenerated.",
            details={"conversation_id": conversation_id, "message_id": message_id, "reason": exc.reason},
        ) from exc
    return await agent_start_service.start_agent_chat(
        request=restored,
        id=target.agent_id,
        current_user=current_user,
        credentials=credentials,
        http_request=http_request,
        delivery=agent_turn_http_response,
    )
