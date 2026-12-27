"""Internal eval endpoints for agent chat and agent listing."""

from typing import Any
from uuid import uuid4

from fastapi import Depends, Header, Path, Query
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel
from starlette.requests import Request as StarletteRequest

from agentflow_core.app.agent_chat_execution import execute_agent_chat
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.authorization import authorize, machine_scope
from agentflow_core.app.endpoints.detached_stream import agent_turn_http_response
from agentflow_core.app.endpoints.eval_environment import validate_eval_environment_header
from agentflow_core.app.endpoints.execution import internal_router
from agentflow_core.app.endpoints.meta import CatalogModelResponse, tenant_model_payloads
from agentflow_core.app.endpoints.principal_guards import (
    MACHINE_EVAL_AGENTS_SCOPE,
    MACHINE_EVAL_CHAT_SCOPE,
    require_scoped_machine_principal,
)
from agentflow_core.app.endpoints.shared import BaseAgentRequest, get_agent_registry
from agentflow_core.app.middleware.auth import get_current_principal, security
from agentflow_core.app.middleware.tracing_middleware import REQUEST_RECEIVED_AT_SCOPE_KEY
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import EXPERIMENT_ORIGIN_TYPE
from agentflow_core.error_codes import ErrorCode
from agentflow_core.evals.actor import eval_guardrails_enabled_from_header, principal_for_eval_environment
from agentflow_core.evals.context import EvalChatContext
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.settings.tenant_config_store import get_agent_display_name_overrides
from agentflow_core.streaming.run_contract import AGENT_CHAT_RESPONSES
from agentflow_core.utils.display_name import resolve_agent_display_name


class EvalConversationRunContextResponse(BaseModel):
    """Post-run context for eval trace enrichment (guardrails, lifecycle status)."""

    id: str
    conversation_id: str
    status: str
    guardrails: dict[str, Any] | None = None


@internal_router.get("/runs/{run_id}", response_model=EvalConversationRunContextResponse)
async def get_eval_conversation_run_context(
    run_id: str = Path(..., description="The conversation run ID from stream_run_started"),
    current_principal: AuthenticatedPrincipal = Depends(get_current_principal),
):
    """Return conversation-run metadata for eval trace enrichment."""
    require_scoped_machine_principal(
        current_principal,
        required_scope=MACHINE_EVAL_CHAT_SCOPE,
        detail="Internal eval run context endpoint requires a machine principal.",
    )
    run = await ConversationService.get_run(run_id)
    if run is None:
        raise ApiError(404, ErrorCode.CONVERSATION_RUN_NOT_FOUND, f"Conversation run {run_id} not found")

    guardrails: dict[str, Any] | None = None
    if isinstance(run.metadata, dict):
        raw_guardrails = run.metadata.get("guardrails")
        if isinstance(raw_guardrails, dict):
            guardrails = raw_guardrails

    return EvalConversationRunContextResponse(
        id=run.id,
        conversation_id=run.conversation_id,
        status=run.status,
        guardrails=guardrails,
    )


async def _internal_experiment_id(conversation_id: str | None, principal: AuthenticatedPrincipal) -> str:
    """The experiment a machine eval turn belongs to: a new one, or the one its conversation already carries.

    A follow-up turn names the conversation its first turn created. Continuing it keeps that conversation's
    experiment; ``execute_agent_chat`` still enforces editor access and refuses every non-experiment conversation.
    """
    if conversation_id is None:
        return str(uuid4())
    conversation = await ConversationService.get_conversation(conversation_id, user_id=principal.user_id)
    if conversation is None or conversation.origin_type != EXPERIMENT_ORIGIN_TYPE or not conversation.origin_id:
        raise ApiError(404, ErrorCode.CONVERSATION_NOT_FOUND, f"Conversation {conversation_id} not found.")
    return conversation.origin_id


@internal_router.post("/{agent_id}/chat", responses=AGENT_CHAT_RESPONSES)
async def chat_with_agent_internal(
    request: BaseAgentRequest,
    http_request: StarletteRequest,
    agent_id: str = Path(..., description="The agent ID"),
    current_principal: AuthenticatedPrincipal = authorize(
        machine_scope(MACHINE_EVAL_CHAT_SCOPE),
        detail="Internal eval chat endpoint requires a machine principal.",
        principal=Depends(get_current_principal),
    ),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    eval_environment: str | None = Header(default=None, alias="X-AgentFlow-Eval-Environment"),
    eval_guardrails: str | None = Header(default=None, alias="X-AgentFlow-Eval-Guardrails"),
):
    """Execute an agent chat turn for internal evaluators using machine auth."""
    eval_environment = validate_eval_environment_header(eval_environment)
    eval_principal = principal_for_eval_environment(current_principal, eval_environment=eval_environment)
    return await execute_agent_chat(
        delivery=agent_turn_http_response,
        request=request,
        id=agent_id,
        current_user=eval_principal,
        credentials=credentials,
        http_request=http_request,
        machine_scope_overrides=(MACHINE_EVAL_CHAT_SCOPE,),
        evaluation=EvalChatContext(
            environment=eval_environment,
            guardrails_enabled=eval_guardrails_enabled_from_header(eval_guardrails, eval_environment=eval_environment),
            experiment_id=await _internal_experiment_id(request.conversation_id, eval_principal),
        ),
        request_started_at=http_request.scope.get(REQUEST_RECEIVED_AT_SCOPE_KEY),
    )


class EvalAgentOption(BaseModel):
    id: str
    name: str
    display_name: str


class EvalAgentsResponse(BaseModel):
    agents: list[EvalAgentOption]


@internal_router.get("/agents", response_model=EvalAgentsResponse)
async def list_eval_agents_internal(
    current_principal: AuthenticatedPrincipal = Depends(get_current_principal),
    include_subagents: bool = Query(
        False,
        description="When true, include sub-agents in the returned eval target list.",
    ),
):
    """List active agents for machine-authenticated eval runners."""
    require_scoped_machine_principal(
        current_principal,
        required_scope=MACHINE_EVAL_AGENTS_SCOPE,
        detail="Internal eval agents endpoint requires a machine principal.",
    )

    registry = get_agent_registry()
    agent_configs = await registry.list_active_agents(include_system_agents=True)
    batch = await registry.get_agents_by_id(
        [cfg.id for cfg in agent_configs if cfg.id],
        use_cache=True,
        exclude_active_sub_agents=not include_subagents,
    )

    overrides = await get_agent_display_name_overrides()
    agents: list[dict[str, str | None]] = []
    for cfg in agent_configs:
        if cfg.id in batch.errors_by_id:
            continue
        agent = batch.agents_by_id.get(cfg.id)
        if agent is None:
            continue
        display_name = resolve_agent_display_name(
            name=agent.name,
            decorator_label=getattr(agent, "label", None),
            tenant_override=overrides.get(agent.name),
        )
        agents.append(
            {
                "id": cfg.id,
                "name": agent.name,
                "display_name": display_name,
            }
        )

    return {"agents": agents}


class EvalModelsResponse(BaseModel):
    models: list[CatalogModelResponse]


@internal_router.get("/models", response_model=EvalModelsResponse, response_model_exclude_unset=True)
async def list_eval_models_internal(
    current_principal: AuthenticatedPrincipal = Depends(get_current_principal),
):
    """List tenant-enabled chat models for machine-authenticated eval dashboards."""
    require_scoped_machine_principal(
        current_principal,
        required_scope=MACHINE_EVAL_AGENTS_SCOPE,
        detail="Internal eval models endpoint requires a machine principal.",
    )
    return {"models": await tenant_model_payloads(current_principal)}


# --- Tool execution ---
