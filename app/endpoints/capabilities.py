"""
Agent Capabilities Endpoints.

This module contains endpoints for agent capabilities:
- POST /capability/plan - Planning capability
- POST /capability/retrieve - Retrieval capability
- POST /capability/reflect - Reflection capability
"""

from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Path
from fastapi.security import HTTPAuthorizationCredentials

from app.endpoints.knowledge_base_scope import resolve_requested_agent_knowledge_base_scope
from app.endpoints.request_context import set_request_tool_context as _set_request_tool_context
from app.endpoints.shared import CapabilityRequest, get_agent_by_id, logger
from app.middleware.auth0_middleware import Auth0User, get_current_user, security
from framework.agents.agent import Agent
from framework.context.tool_context import set_agent_id, set_agent_name, set_knowledge_bases
from framework.models.executable import EventType
from framework.services.access_control_service import require_conversation_access
from framework.utils.event_collection import get_end_event_result, visible_text_delta

router = APIRouter(
    prefix="/agent",
    tags=["agent-capabilities"],
)

# =============================================================================
# CAPABILITY ENDPOINTS
# =============================================================================


def _ensure_capability_enabled(agent: Any, capability_flag: str, error_detail: str) -> None:
    """Fail fast when requested capability is disabled on the target agent."""
    if not getattr(agent.config, capability_flag, False):
        raise HTTPException(status_code=400, detail=error_detail)


def _build_capability_call_id(request_call_id: str | None, prefix: str, agent_id: str) -> str:
    """Use explicit call_id when provided, otherwise deterministic internal ID."""
    return request_call_id or f"{prefix}_{agent_id}"


async def _bind_capability_context(
    *,
    agent: Any,
    current_user: Auth0User,
    credentials: HTTPAuthorizationCredentials | None,
    knowledge_bases: list[str] | None = None,
) -> None:
    """Bind request and agent scope before invoking capability tools."""
    await _set_request_tool_context(current_user=current_user, credentials=credentials)
    agent_id = getattr(agent, "_db_agent_id", None) or getattr(agent.config, "id", None)
    if agent_id:
        set_agent_id(agent_id)
    if getattr(agent, "name", None):
        set_agent_name(agent.name)
    if knowledge_bases is not None:
        set_knowledge_bases(knowledge_bases)


async def _collect_capability_result(events: AsyncIterator[Any]) -> Any:
    """Aggregate streamed capability delta events into a final result payload."""
    result_content: Any = ""
    async for event in events:
        if event.type == EventType.ERROR:
            content = event.content if isinstance(event.content, dict) else {}
            raise HTTPException(
                status_code=500,
                detail=content.get("error_message") or "Capability execution failed",
            )
        has_result, end_result = get_end_event_result(event)
        if has_result:
            result_content = end_result
            continue
        delta_text = visible_text_delta(event)
        if delta_text is not None:
            result_content = result_content + delta_text if isinstance(result_content, str) else delta_text
        elif event.type == EventType.DELTA and isinstance(event.content, dict) and "result" in event.content:
            result_content = event.content["result"]
    return result_content


async def _load_capability_history(
    *,
    conversation_id: str | None,
    user_id: str,
) -> list[dict[str, Any]]:
    if not conversation_id:
        return []

    await require_conversation_access(conversation_id, user_id)
    try:
        return await Agent._rebuild_llm_history_from_parts(
            conversation_id,
            parent_call_id=None,
        )
    except ValueError as e:
        logger.warning(
            f"Skipping capability conversation history for conversation '{conversation_id}' "
            f"due to integrity validation: {e}"
        )
        return []


@router.post("/{id}/capability/plan")
async def call_planning_capability(
    request: CapabilityRequest,
    id: str = Path(..., description="The agent ID"),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """Call the planning capability of an agent."""
    agent = await get_agent_by_id(id)
    await _bind_capability_context(agent=agent, current_user=current_user, credentials=credentials)
    conversation_history = await _load_capability_history(
        conversation_id=request.conversation_id,
        user_id=current_user.auth0_user_id,
    )

    # ``enable_planning`` is instruction-only now; the planning capability is the
    # tool itself, so gate on the agent actually having it (catalog-disablable).
    if agent.tool_manager.get_tool("planning") is None:
        raise HTTPException(status_code=400, detail="Agent does not have the planning tool enabled")
    call_id = _build_capability_call_id(request.call_id, "plan", id)
    result = await _collect_capability_result(
        agent.plan(
            query=request.query,
            conversation_history=conversation_history,
            call_id=call_id,
            parent_call_id=None,
            root_call_id=None,
        )
    )
    return {"result": result}


@router.post("/{id}/capability/retrieve")
async def call_retrieval_capability(
    request: CapabilityRequest,
    id: str = Path(..., description="The agent ID"),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """Call the retrieval capability of an agent."""
    agent = await get_agent_by_id(id)
    await _bind_capability_context(agent=agent, current_user=current_user, credentials=credentials)
    allowed_kb_ids = await resolve_requested_agent_knowledge_base_scope(
        agent_db_id=getattr(agent, "_db_agent_id", None),
        agent_name=agent.name,
        requested_kb_ids=request.knowledge_bases,
        current_user=current_user,
    )
    if allowed_kb_ids is not None:
        set_knowledge_bases(allowed_kb_ids)
    conversation_history = await _load_capability_history(
        conversation_id=request.conversation_id,
        user_id=current_user.auth0_user_id,
    )

    call_id = _build_capability_call_id(request.call_id, "retrieve", id)
    result = await _collect_capability_result(
        agent.retrieve(
            query=request.query,
            knowledge_bases=allowed_kb_ids,
            limit=request.limit,
            search_type=request.search_type,
            conversation_history=conversation_history,
            call_id=call_id,
            parent_call_id=None,
            root_call_id=None,
        )
    )
    return {"result": result}


@router.post("/{id}/capability/reflect")
async def call_reflection_capability(
    request: CapabilityRequest,
    id: str = Path(..., description="The agent ID"),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """Call the reflection capability of an agent."""
    agent = await get_agent_by_id(id)
    await _bind_capability_context(agent=agent, current_user=current_user, credentials=credentials)
    conversation_history = await _load_capability_history(
        conversation_id=request.conversation_id,
        user_id=current_user.auth0_user_id,
    )

    _ensure_capability_enabled(
        agent,
        "enable_reflection",
        "Agent does not have reflection capability enabled",
    )
    call_id = _build_capability_call_id(request.call_id, "reflect", id)

    # Reflection requires original query and response.
    if not request.original_query or not request.response:
        raise HTTPException(
            status_code=400,
            detail="Reflection requires both original_query and response",
        )

    result = await _collect_capability_result(
        agent.reflect(
            response=request.response,
            original_query=request.original_query,
            conversation_history=conversation_history,
            call_id=call_id,
            parent_call_id=None,
            root_call_id=None,
        )
    )
    return {"result": result}
