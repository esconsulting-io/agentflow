"""HTTP adapters for the shared agent start service."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Security
from fastapi.security import HTTPAuthorizationCredentials
from starlette.requests import Request as StarletteRequest

from agentflow_core.app import agent_chat_execution, agent_prewarm
from agentflow_core.app.authorization import authorize, user_or_machine_scope
from agentflow_core.app.conversation_access import require_conversation_access
from agentflow_core.app.conversations.failed_turn_retry import FailedTurnRetryRefused, load_failed_turn_retry_target
from agentflow_core.app.endpoints.detached_stream import agent_turn_http_response
from agentflow_core.app.endpoints.execution_principal import bind_selected_scope_partition
from agentflow_core.app.endpoints.failed_turn_retry import (
    FailedTurnRetryRequest,
    failed_turn_retry_http_error,
    restore_failed_turn_request,
)
from agentflow_core.app.endpoints.principal_guards import MACHINE_AGENT_CHAT_SCOPE
from agentflow_core.app.endpoints.shared import BaseAgentRequest
from agentflow_core.app.middleware.auth import get_current_principal, security
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.streaming.run_contract import AGENT_CHAT_RESPONSES

router = APIRouter(
    prefix="",
    tags=["agent-execution"],
)

# Agent chat execution: a user, or a machine token with agentflow:agent:chat (SEC-2). The start service keeps its
# own check for callers that do not come through these routes.
_AGENT_CHAT_ACTOR = authorize(
    user_or_machine_scope(MACHINE_AGENT_CHAT_SCOPE),
    detail="Machine token is missing required scope for agent chat execution.",
    principal=Security(get_current_principal, scopes=[MACHINE_AGENT_CHAT_SCOPE]),
)
AgentChatPrincipal = Annotated[AuthenticatedPrincipal, _AGENT_CHAT_ACTOR]

internal_router = APIRouter(
    prefix="/internal/evals",
    tags=["agent-execution"],
)


@router.post(
    "/conversations/{conversation_id}/turns/{message_id}/retry",
    responses=AGENT_CHAT_RESPONSES,
    dependencies=[Depends(bind_selected_scope_partition)],
)
async def retry_failed_conversation_turn(
    conversation_id: Annotated[str, Path(min_length=1, max_length=255)],
    message_id: Annotated[str, Path(min_length=1, max_length=255)],
    request: FailedTurnRetryRequest,
    http_request: StarletteRequest,
    current_user: AgentChatPrincipal,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(security)],
) -> Any:
    """Retry the owned failed turn's accepted input, changing only delivery options."""
    await require_conversation_access(conversation_id, current_user.user_id, required_access_level="editor")
    try:
        target = await load_failed_turn_retry_target(
            conversation_id=conversation_id, message_id=message_id, user_id=current_user.user_id
        )
        restored = restore_failed_turn_request(
            target, conversation_id=conversation_id, message_id=message_id, delivery=request
        )
    except FailedTurnRetryRefused as exc:
        raise failed_turn_retry_http_error(exc, conversation_id=conversation_id, message_id=message_id) from exc
    return await agent_chat_execution.start_agent_chat(
        delivery=agent_turn_http_response,
        request=restored,
        id=target.agent_id,
        current_user=current_user,
        credentials=credentials,
        http_request=http_request,
    )


@router.post(
    "/agents/{agent_id}/chat",
    responses=AGENT_CHAT_RESPONSES,
)
async def chat_with_agent(
    request: BaseAgentRequest,
    http_request: StarletteRequest,
    id: str = Path(..., alias="agent_id", description="The agent id"),
    current_user: AuthenticatedPrincipal = _AGENT_CHAT_ACTOR,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> Any:
    """Execute an agent with the given message (tenant-scoped, user or machine auth)."""
    return await agent_chat_execution.start_agent_chat(
        delivery=agent_turn_http_response,
        request=request,
        id=id,
        current_user=current_user,
        credentials=credentials,
        http_request=http_request,
    )


@router.post("/agents/{agent_id}/prewarm", status_code=202)
async def prewarm_agent_cache(
    http_request: StarletteRequest,
    id: str = Path(..., alias="agent_id", description="The agent id"),
    current_user: AuthenticatedPrincipal = _AGENT_CHAT_ACTOR,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> agent_prewarm.PrewarmResponse:
    """Pre-warm the provider prompt cache for an agent's stable prefix.

    Fired fire-and-forget by the SPA on chat-input focus. Assembles the *same*
    system message + tool definitions a real chat turn produces for this
    agent/tenant (via the agent's own prompt + tool builders) and schedules one
    near-empty completion that writes the cacheable prefix to the provider cache.
    When the user's first real message arrives moments later it reads the warm
    cache instead of cold-processing the prefix, cutting first-token latency.

    The provider prefill is the multi-second cold cost this feature moves off the
    critical path, so the warm call is scheduled as a background task and the
    request returns ``202 Accepted`` immediately — it never holds the connection
    open for the prefill. Authentication, agent load, model resolution, prefix
    assembly, and the provider-support check all run synchronously so a
    misconfigured request still fails loud to the caller; only the LLM call is
    backgrounded. Warm failures are logged by ``fire_and_forget`` and never
    surfaced to the client (the SPA does not consume the warm result).

    The SPA warms once per agent and conversation, so a new chat warms twice and
    every opened conversation warms again. With Redis configured, a warm first
    claims its exact prefix (tenant, agent, model, messages, tools) for
    ``_PREWARM_CLAIM_SECONDS``; a warm that finds the claim held returns
    ``{"status": "warm"}`` without a provider call. Without Redis every warm is
    sent.
    """
    return await agent_prewarm.prewarm_agent_cache(
        id=id, current_user=current_user, credentials=credentials, http_request=http_request
    )


# These modules register the specialized HTTP routes on these shared router objects.
from agentflow_core.app.endpoints import (  # noqa: E402, F401
    conversation_compression as _conversation_compression,
    direct_runs as _direct_runs,
    internal_evals as _internal_evals,
    turn_operations as _turn_operations,
)
