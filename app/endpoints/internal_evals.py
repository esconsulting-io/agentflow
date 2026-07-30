"""Internal eval endpoints for agent chat and agent listing."""

from typing import Any, Literal

from fastapi import Depends, Header, HTTPException, Path, Query
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel

from app.endpoints.execution import _chat_with_agent_impl, internal_router
from app.endpoints.principal_guards import (
    MACHINE_EVAL_AGENTS_SCOPE,
    MACHINE_EVAL_CHAT_SCOPE,
    require_scoped_machine_principal,
)
from app.endpoints.shared import BaseAgentRequest, get_agent_registry
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal, security
from app.schemas.internal_evals import EvalGoalTurnRequest, EvalGoalTurnResponse
from framework.agents.display_name import resolve_agent_display_name
from framework.evals.context import fixture_scope
from framework.services.conversation_service import ConversationService
from framework.services.goal_continuation_runner import (
    goal_continuation_follow_up_call_id,
    run_goal_continuation_follow_up,
)
from framework.services.goal_service import GoalService, GoalServiceError
from framework.services.goal_start_follow_up import (
    create_goal_start_follow_up_run,
    run_goal_start_follow_up,
)
from framework.services.tenant_config_service import get_agent_display_name_overrides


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
        raise HTTPException(status_code=404, detail=f"Conversation run {run_id} not found")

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


@internal_router.post("/{id}/chat")
async def chat_with_agent_internal(
    request: BaseAgentRequest,
    id: str = Path(..., description="The agent ID"),
    current_principal: AuthenticatedPrincipal = Depends(get_current_principal),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    fixture_set: Literal["demo", "core", "misdirection"] | None = Header(
        default=None, alias="X-AgentFlow-Eval-Fixture-Set"
    ),
):
    """Execute an agent chat turn for internal evaluators using machine auth."""
    require_scoped_machine_principal(
        current_principal,
        required_scope=MACHINE_EVAL_CHAT_SCOPE,
        detail="Internal eval chat endpoint requires a machine principal.",
    )
    return await _chat_with_agent_impl(
        request=request,
        id=id,
        current_user=current_principal,
        credentials=credentials,
        machine_scope_overrides=(MACHINE_EVAL_CHAT_SCOPE,),
        eval_fixture_set=fixture_set,
    )


@internal_router.post("/{id}/goal-turn", response_model=EvalGoalTurnResponse)
async def run_goal_turn_internal(
    request: EvalGoalTurnRequest,
    id: str = Path(..., description="The root agent ID"),
    current_principal: AuthenticatedPrincipal = Depends(get_current_principal),
    fixture_set: Literal["demo", "core", "misdirection"] | None = Header(
        default=None, alias="X-AgentFlow-Eval-Fixture-Set"
    ),
) -> EvalGoalTurnResponse:
    """Run one fixture-backed unattended goal turn through its production driver."""
    require_scoped_machine_principal(
        current_principal,
        required_scope=MACHINE_EVAL_CHAT_SCOPE,
        detail="Internal eval goal turn endpoint requires a machine principal.",
    )
    if fixture_set is None:
        raise HTTPException(status_code=400, detail="Internal eval goal turns require a fixture set.")

    if request.trigger == "start":
        conversation = await ConversationService.create_conversation(
            owner_user_id=current_principal.user_id,
            title=request.goal.objective,
            agent_id=id,
            origin_type="system_chat",
        )
    else:
        conversation = await ConversationService.get_conversation(request.conversation_id)
        if conversation is None:
            raise HTTPException(status_code=404, detail=f"Conversation {request.conversation_id} not found")
        if conversation.owner_user_id != current_principal.user_id:
            raise HTTPException(status_code=403, detail="Internal eval goal turn conversation owner mismatch.")
        if conversation.agent_id != id:
            raise HTTPException(status_code=409, detail="Internal eval goal turn agent mismatch.")

    try:
        if request.trigger == "start":
            snapshot = await GoalService.create_goal(
                request.goal.to_goal_create(
                    conversation_id=conversation.id,
                    created_by_user_id=current_principal.user_id,
                )
            )
            run = await create_goal_start_follow_up_run(
                snapshot=snapshot,
                user_id=current_principal.user_id,
                agent_id=id,
            )
            root_call_id = run.root_call_id
            if root_call_id is None:
                raise RuntimeError("Goal start driver run is missing its root call id.")
            with fixture_scope(fixture_set):
                result = await run_goal_start_follow_up(
                    snapshot,
                    conversation_run_id=run.id,
                    root_call_id=root_call_id,
                )
            conversation_run_id = run.id
        else:
            snapshot = await GoalService.get_active_goal(conversation.id)
            if snapshot is None:
                raise HTTPException(status_code=409, detail="Conversation has no agent-active goal to continue.")
            active_continuations = [
                continuation
                for continuation in await GoalService.list_continuations(snapshot.goal.id, limit=20)
                if continuation.status == "active"
            ]
            if len(active_continuations) != 1:
                raise HTTPException(
                    status_code=409,
                    detail="Continuation eval turns require exactly one active continuation.",
                )
            record = await GoalService.record_continuation_request(
                active_continuations[0].id,
                request.continuation.to_continuation_request(),
            )
            root_call_id = goal_continuation_follow_up_call_id(record)
            with fixture_scope(fixture_set):
                result = await run_goal_continuation_follow_up(record)
            run = await ConversationService.get_run_by_root_call_id(root_call_id)
            if run is None:
                raise RuntimeError("Goal continuation driver did not persist its conversation run.")
            conversation_run_id = run.id
    except GoalServiceError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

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


@internal_router.get("/agents")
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


# --- Tool execution ---
