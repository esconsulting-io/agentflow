"""Internal eval endpoints for agent chat and agent listing."""

from typing import Any
from uuid import uuid4

from fastapi import Depends, Header, Path, Query
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel
from starlette.requests import Request as StarletteRequest

from app.agent_chat_execution import execute_agent_chat
from app.api_errors import ApiError
from app.authorization import authorize, machine_scope
from app.endpoints.conversation_goals import start_authorized_conversation_goal
from app.endpoints.conversation_principal import get_conversation_principal
from app.endpoints.detached_stream import agent_turn_http_response
from app.endpoints.execution import internal_router
from app.endpoints.execution_principal import bind_selected_scope_partition
from app.endpoints.meta import CatalogModelResponse, tenant_model_payloads
from app.endpoints.principal_guards import (
    MACHINE_EVAL_AGENTS_SCOPE,
    MACHINE_EVAL_CHAT_SCOPE,
    require_scoped_machine_principal,
)
from app.endpoints.shared import BaseAgentRequest, get_agent_registry
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal, security
from app.middleware.tracing_middleware import REQUEST_RECEIVED_AT_SCOPE_KEY
from app.schemas.goals import GoalOverviewResponse, GoalStartRequest
from app.schemas.internal_evals import EvalGoalTurnRequest, EvalGoalTurnResponse
from framework.batch.job_metadata import parse_metadata_dict
from framework.batch.job_store import get_status
from framework.batch.processor import process_goal_continuation_follow_up_job, process_goal_timer_job
from framework.database.base import EXPERIMENT_ORIGIN_TYPE
from framework.database.connection import require_resolved_tenant_name
from framework.error_codes import ErrorCode
from framework.evals.actor import eval_guardrails_enabled_from_header, principal_for_eval_environment
from framework.evals.context import EvalChatContext, eval_environment_scope
from framework.extensions.eval_environment_registry import eval_environment_registry
from framework.services.conversation_service import ConversationService
from framework.services.goal_continuation_jobs import goal_continuation_follow_up_job_id
from framework.services.goal_continuation_runner import (
    goal_wake_follow_up_call_id,
    run_goal_wake_follow_up,
)
from framework.services.goal_service import GoalService, GoalServiceError
from framework.services.goal_start_follow_up import goal_start_follow_up_call_id
from framework.services.goal_timer_jobs import GOAL_TIMER_OPERATION, goal_timer_job_id
from framework.services.goal_wake_types import WakeReason
from framework.services.tenant_config_service import get_agent_display_name_overrides
from framework.streaming.run_contract import AGENT_CHAT_RESPONSES
from framework.utils.display_name import resolve_agent_display_name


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


def validate_eval_environment_header(eval_environment: str | None) -> str | None:
    """Return the `X-AgentFlow-Eval-Environment` value when it names a registered eval environment; 422 otherwise."""
    if eval_environment is None:
        return None
    if eval_environment_registry.get(eval_environment) is None:
        raise ApiError(422, ErrorCode.EVALUATION_ENVIRONMENT_INVALID, f"Unknown eval environment {eval_environment!r}.")
    return eval_environment


def require_goal_seed_environment(principal: AuthenticatedPrincipal, environment: str) -> None:
    require_scoped_machine_principal(
        principal,
        required_scope=MACHINE_EVAL_CHAT_SCOPE,
        detail="Eval-backed goal seed requires a machine eval principal.",
    )
    validate_eval_environment_header(environment)


@internal_router.post(
    "/conversations/{conversation_id}/goal",
    response_model=GoalOverviewResponse,
    status_code=201,
    dependencies=[Depends(bind_selected_scope_partition)],
)
async def seed_eval_goal(
    http_request: StarletteRequest,
    conversation_id: str,
    payload: GoalStartRequest,
    eval_environment: str = Header(alias="X-AgentFlow-Eval-Environment"),
    current_principal: AuthenticatedPrincipal = authorize(
        machine_scope(MACHINE_EVAL_CHAT_SCOPE),
        detail="Eval-backed goal seed requires a machine eval principal.",
        principal=Depends(get_conversation_principal),
    ),
) -> GoalOverviewResponse:
    """Seed a durable goal for the internal unattended driver."""
    validate_eval_environment_header(eval_environment)
    return await start_authorized_conversation_goal(
        http_request, payload, conversation_id, current_principal, eval_environment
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


@internal_router.post("/{agent_id}/goal-turn", response_model=EvalGoalTurnResponse)
async def run_goal_turn_internal(
    request: EvalGoalTurnRequest,
    agent_id: str = Path(..., description="The root agent ID"),
    current_principal: AuthenticatedPrincipal = authorize(
        machine_scope(MACHINE_EVAL_CHAT_SCOPE),
        detail="Internal eval goal turn endpoint requires a machine principal.",
        principal=Depends(get_current_principal),
    ),
    eval_environment: str | None = Header(default=None, alias="X-AgentFlow-Eval-Environment"),
) -> EvalGoalTurnResponse:
    """Run one eval-environment-backed unattended goal turn through its production driver."""
    eval_environment = validate_eval_environment_header(eval_environment)
    if eval_environment is None:
        raise ApiError(
            400, ErrorCode.EVALUATION_ENVIRONMENT_REQUIRED, "Internal eval goal turns require an eval environment."
        )

    conversation = await ConversationService.get_conversation(request.conversation_id)
    if conversation is None:
        raise ApiError(404, ErrorCode.CONVERSATION_NOT_FOUND, f"Conversation {request.conversation_id} not found")
    eval_principal = principal_for_eval_environment(current_principal, eval_environment=eval_environment)
    if conversation.owner_user_id not in {current_principal.user_id, eval_principal.user_id}:
        raise ApiError(
            403,
            ErrorCode.EVALUATION_CONVERSATION_OWNER_MISMATCH,
            "Internal eval goal turn conversation owner mismatch.",
        )
    if conversation.agent_id != agent_id:
        raise ApiError(409, ErrorCode.CONVERSATION_AGENT_MISMATCH, "Internal eval goal turn agent mismatch.")

    try:
        if request.trigger == "start":
            result = await GoalService.get_latest_conversation_goal(conversation.id)
            if result is None:
                raise ApiError(
                    409, ErrorCode.EVALUATION_SEEDED_GOAL_REQUIRED, "Conversation has no seeded goal turn to collect."
                )
            root_call_id = goal_start_follow_up_call_id(result.goal.id)
            run = await ConversationService.get_run_by_root_call_id(root_call_id)
            if run is None:
                raise ApiError(
                    409, ErrorCode.EVALUATION_GOAL_START_INCOMPLETE, "Seeded goal has no completed start driver run."
                )
            conversation_run_id = run.id
        else:
            snapshot = await GoalService.get_active_goal(conversation.id)
            if snapshot is None:
                raise ApiError(
                    409, ErrorCode.EVALUATION_ACTIVE_GOAL_REQUIRED, "Conversation has no agent-active goal to continue."
                )
            active_continuations = [
                continuation
                for continuation in await GoalService.list_continuations(snapshot.goal.id, limit=20)
                if continuation.status == "active"
            ]
            if len(active_continuations) != 1:
                raise ApiError(
                    409,
                    ErrorCode.EVALUATION_CONTINUATION_COUNT_INVALID,
                    "Continuation eval turns require exactly one active continuation.",
                )
            continuation = active_continuations[0]
            if request.trigger == "continuation":
                if continuation.workflow_run_id is None:
                    raise ApiError(
                        409,
                        ErrorCode.EVALUATION_WORKFLOW_CONTINUATION_REQUIRED,
                        "Continuation eval turns require an active workflow-backed continuation.",
                    )
                record = await GoalService.record_continuation_request(
                    continuation.id,
                    request.continuation.to_continuation_request(actor_id=continuation.workflow_run_id),
                    goal_id=snapshot.goal.id,
                    wake_reason=WakeReason.EVENT_FIRED,
                )
                root_call_id = goal_wake_follow_up_call_id(record)
                with eval_environment_scope(eval_environment):
                    result = await run_goal_wake_follow_up(record)
            else:
                timer_job_id = goal_timer_job_id(continuation.id, request.branch_id)
                timer_job = await get_status(timer_job_id)
                if timer_job is None:
                    raise ApiError(
                        409,
                        ErrorCode.EVALUATION_CONTINUATION_TIMER_MISSING,
                        "Active continuation has no matching persisted timer.",
                    )
                metadata = parse_metadata_dict(timer_job.get("metadata"))
                config = metadata.get("config") if metadata is not None else None
                if (
                    metadata is None
                    or timer_job["status"] != "queued"
                    or metadata.get("operation") != GOAL_TIMER_OPERATION
                    or not isinstance(config, dict)
                    or config.get("goal_id") != snapshot.goal.id
                    or config.get("continuation_id") != continuation.id
                    or config.get("branch_id") != request.branch_id
                    or not isinstance(config.get("wake_reason"), str)
                    or not isinstance(config.get("wake_payload"), dict)
                ):
                    raise ApiError(
                        409,
                        ErrorCode.EVALUATION_CONTINUATION_TIMER_MISSING,
                        "Active continuation has no matching persisted timer.",
                    )
                with eval_environment_scope(eval_environment):
                    wake = await process_goal_timer_job(
                        job_id=timer_job_id,
                        goal_id=snapshot.goal.id,
                        continuation_id=continuation.id,
                        branch_id=request.branch_id,
                        wake_reason=config["wake_reason"],
                        wake_payload=config["wake_payload"],
                    )
                    if wake is None or wake.record is None:
                        raise ApiError(
                            409,
                            ErrorCode.EVALUATION_GOAL_TIMER_UNAVAILABLE,
                            "Goal timer is not due or was claimed concurrently.",
                        )
                    record = wake.record
                    root_call_id = goal_wake_follow_up_call_id(record)
                    await process_goal_continuation_follow_up_job(
                        tenant_id=require_resolved_tenant_name(),
                        job_id=goal_continuation_follow_up_job_id(
                            continuation_id=record.continuation_id,
                            idempotency_key=record.idempotency_key,
                        ),
                        continuation_id=record.continuation_id,
                        idempotency_key=record.idempotency_key,
                        user_id=(
                            snapshot.goal.created_by_user_id or conversation.owner_user_id or current_principal.user_id
                        ),
                    )
                result = await GoalService.get_goal(snapshot.goal.id)
            run = await ConversationService.get_run_by_root_call_id(root_call_id)
            if run is None:
                raise RuntimeError("Goal continuation driver did not persist its conversation run.")
            conversation_run_id = run.id
    except GoalServiceError as exc:
        raise ApiError(409, ErrorCode.EVALUATION_GOAL_TURN_CONFLICT, str(exc)) from exc

    if result is None:
        raise RuntimeError("Unattended goal driver did not return durable goal state.")

    transcript = await ConversationService.get_conversation_parts(
        conversation.id,
        root_call_id=root_call_id,
    )
    continuations = await GoalService.list_continuations(result.goal.id, limit=20)
    return EvalGoalTurnResponse(
        conversation_id=conversation.id,
        conversation_run_id=conversation_run_id,
        root_call_id=root_call_id,
        transcript=transcript,
        goal=result,
        continuations=continuations,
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
