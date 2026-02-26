"""
Agent Capabilities Endpoints.

This module contains endpoints for agent capabilities:
- POST /capability/retrieve - Retrieval capability
- POST /capability/plan - Planning capability
- POST /capability/reflect - Reflection capability
"""

from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Path

from app.endpoints.shared import CapabilityRequest, get_agent_by_id, logger
from framework.agents.agent import Agent
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.services.access_control_service import require_conversation_access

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


async def _collect_capability_result(events: AsyncIterator[Any]) -> Any:
    """Aggregate streamed capability delta events into a final result payload."""
    result_content: Any = ""
    async for event in events:
        if event.type.value != "delta" or not event.content:
            continue
        if isinstance(event.content, str):
            result_content = (
                result_content + event.content
                if isinstance(result_content, str)
                else event.content
            )
        elif isinstance(event.content, dict) and "result" in event.content:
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
            "Skipping capability conversation history for conversation '%s' due to integrity validation: %s",
            conversation_id,
            e,
        )
        return []


@router.post("/{agent_id}/capability/retrieve")
async def call_retrieval_capability(
    request: CapabilityRequest,
    agent_id: str = Path(..., description="The agent ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """Call the retrieval capability of an agent."""
    agent = await get_agent_by_id(agent_id)
    conversation_history = await _load_capability_history(
        conversation_id=request.conversation_id,
        user_id=current_user.auth0_user_id,
    )

    _ensure_capability_enabled(
        agent,
        "enable_retrieval",
        "Agent does not have retrieval capability enabled",
    )
    call_id = _build_capability_call_id(request.call_id, "retrieve", agent_id)
    result = await _collect_capability_result(
        agent.retrieve(
            query=request.query,
            conversation_history=conversation_history,
            call_id=call_id,
            parent_call_id=None,
            root_call_id=None,
        )
    )
    return {"result": result}


@router.post("/{agent_id}/capability/plan")
async def call_planning_capability(
    request: CapabilityRequest,
    agent_id: str = Path(..., description="The agent ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """Call the planning capability of an agent."""
    agent = await get_agent_by_id(agent_id)
    conversation_history = await _load_capability_history(
        conversation_id=request.conversation_id,
        user_id=current_user.auth0_user_id,
    )

    _ensure_capability_enabled(
        agent,
        "enable_planning",
        "Agent does not have planning capability enabled",
    )
    call_id = _build_capability_call_id(request.call_id, "plan", agent_id)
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




@router.post("/{agent_id}/capability/reflect")
async def call_reflection_capability(
    request: CapabilityRequest,
    agent_id: str = Path(..., description="The agent ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """Call the reflection capability of an agent."""
    agent = await get_agent_by_id(agent_id)
    conversation_history = await _load_capability_history(
        conversation_id=request.conversation_id,
        user_id=current_user.auth0_user_id,
    )

    _ensure_capability_enabled(
        agent,
        "enable_reflection",
        "Agent does not have reflection capability enabled",
    )
    call_id = _build_capability_call_id(request.call_id, "reflect", agent_id)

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
