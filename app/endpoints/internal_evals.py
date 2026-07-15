"""Internal eval endpoints for agent chat and agent listing."""

import asyncio
from typing import Any, Literal
import uuid

from fastapi import Depends, Header, HTTPException, Path, Query
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.endpoints.execution import _chat_with_agent_impl, internal_router
from app.endpoints.principal_guards import (
    MACHINE_EVAL_AGENTS_SCOPE,
    MACHINE_EVAL_CHAT_SCOPE,
    require_scoped_machine_principal,
)
from app.endpoints.shared import BaseAgentRequest, get_agent_registry, logger
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal, security
from framework.agents.display_name import resolve_agent_display_name
from framework.database.connection import get_database
from framework.services.conversation_service import ConversationService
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
    fixture_set: Literal["demo", "core"] | None = Header(default=None, alias="X-AgentFlow-Eval-Fixture-Set"),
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


async def _load_sub_agent_child_ids() -> set[str]:
    """Return agent IDs that are children in agent_subagents."""
    db = await get_database()
    try:
        async with db.async_session_factory() as session:
            rows = await session.execute(
                text("SELECT DISTINCT child_id::text FROM agent_subagents WHERE is_active = true")
            )
            return {str(row[0]) for row in rows if row and row[0]}
    except (RuntimeError, ValueError, OSError, SQLAlchemyError) as exc:
        error_id = f"eval-subagent-filter-{uuid.uuid4().hex[:12]}"
        logger.error(
            "Failed to load sub-agent IDs for eval listing",
            event="eval_agents.subagent_filter_failed",
            data={"error_id": error_id, "error": str(exc)},
        )
        raise HTTPException(
            status_code=503,
            detail=f"Unable to apply eval sub-agent filter. error_id={error_id}",
        ) from exc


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
    if not include_subagents:
        child_ids = await _load_sub_agent_child_ids()
        if child_ids:
            agent_configs = [cfg for cfg in agent_configs if str(cfg.id) not in child_ids]

    loaded_agents = await asyncio.gather(
        *(registry.get_agent_by_id(cfg.id, use_cache=True) for cfg in agent_configs),
        return_exceptions=True,
    )

    overrides = await get_agent_display_name_overrides()
    agents: list[dict[str, str | None]] = []
    for cfg, agent in zip(agent_configs, loaded_agents, strict=False):
        if isinstance(agent, BaseException) or agent is None:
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
