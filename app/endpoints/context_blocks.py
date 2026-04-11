"""
Context Blocks API Endpoints.

Exposes the runtime context block registry for listing and building
agent context blocks.
"""

from fastapi import APIRouter, Depends, HTTPException, Path
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.endpoints.request_context import set_request_tool_context
from app.endpoints.shared import get_agent_by_id, logger
from app.execution.request_preparation import _extract_personalization, _load_user_settings
from framework.context.tool_context import set_personalization
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.prompts.block_registry import global_prompt_block_registry

router = APIRouter(
    prefix="/agent",
    tags=["context-blocks"],
)
security = HTTPBearer(auto_error=False)


@router.get(
    "/{id}/context/blocks",
    summary="List Context Blocks",
    dependencies=[Depends(get_current_user)],
)
async def list_context_blocks(id: str = Path(..., description="The agent ID")):
    """List registered context blocks for an agent."""
    agent = await get_agent_by_id(id)
    registrations = global_prompt_block_registry.get_blocks_for_agent(agent.name)
    return [{"name": reg.name, "agents": reg.agents} for reg in registrations]


@router.post("/{id}/context/blocks/build", summary="Build Context Blocks")
async def build_context_blocks(
    id: str = Path(..., description="The agent ID"),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """Build all context blocks for an agent and return the rendered content.

    Requires authentication so context blocks can access tenant-scoped data
    (CRM, tasks, memory, etc.) via the bearer token.
    """
    agent = await get_agent_by_id(id)
    set_request_tool_context(current_user=current_user, credentials=credentials)
    user_settings = await _load_user_settings(current_user.auth0_user_id)
    personalization_data = _extract_personalization(user_settings)
    if personalization_data is not None:
        set_personalization(personalization_data)

    try:
        blocks = await global_prompt_block_registry.build_blocks(agent.name)
    except Exception as e:
        logger.error("Error building context blocks for agent %s: %s", id, e, exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to build context blocks") from e

    return {"agent_id": id, "agent_name": agent.name, "blocks": blocks}
