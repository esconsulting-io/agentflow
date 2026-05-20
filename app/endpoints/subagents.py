# pyright: reportArgumentType=false
"""
Sub-Agent Management Endpoints

Provides CRUD operations for dynamic sub-agents.
System sub-agents (code-based) are read-only.
"""

import asyncio
from typing import Any
import uuid

from fastapi import APIRouter, Depends, HTTPException, Path, status
from pydantic import BaseModel, Field, field_validator

from app.endpoints.principal_guards import require_tenant_admin_principal
from app.endpoints.shared import config_to_dict, get_agent_by_id, require_sub_agent
from app.middleware.auth0_middleware import Auth0User, get_current_principal
from framework.agents.display_name import resolve_agent_display_name
from framework.database.connection import get_database
from framework.llm.model_registry import normalize_llm_config
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import AgentConfig
from framework.personalization import normalize_style, normalize_voice
from framework.registry import tool_registry
from framework.services.subagent_service import SubAgentService
from framework.services.tenant_config_service import (
    get_agent_display_name_override,
    get_agent_display_name_overrides,
)
from framework.utils.icon_resolver import IconResolver

logger = get_logger()


class _Sentinel:
    """Marker for "no tenant_override supplied" so callers can pass ``None``
    meaning "no override exists, use decorator label" while leaving the
    parameter unset to trigger an automatic lookup."""


_UNSET = _Sentinel()

# Router with authentication required for all routes
router = APIRouter(
    prefix="/agent/{id}/subagents",
    tags=["Sub-Agents"],
)


class SubAgentCreateRequest(BaseModel):
    """Request model for creating a sub-agent."""

    name: str = Field(..., min_length=1, max_length=255, description="Sub-agent name")
    description: str = Field(..., min_length=1, description="Sub-agent description")
    system_prompt: str | None = Field(None, description="Custom system prompt")
    llm_config: dict[str, Any] | None = Field(default=None, description="LLM configuration")
    icon: str | None = Field(default="users", description="UI icon name")
    icon_type: str | None = Field(default="heroicon", description="Icon type (heroicon, custom, provider, emoji, url)")
    icon_color: str | None = Field(default=None, description="Icon color (e.g., blue, red, green)")
    animation_type: str | None = Field(default=None, description="Icon animation type")
    enable_planning: bool = Field(default=False, description="Enable planning capability")
    enable_reflection: bool = Field(default=False, description="Enable reflection capability")
    voice: str = Field(default="default", description="Default response voice")
    style: str = Field(default="default", description="Default response structure")
    custom_instructions: str | None = Field(None, description="Custom instructions")
    tool_assignments: list[str] | None = Field(default=None, description="List of tool names to assign")
    knowledge_bases: list[str] | None = Field(default=None, description="List of KB IDs for retrieval")

    @field_validator("voice")
    @classmethod
    def normalize_voice_setting(cls, value: str) -> str:
        return normalize_voice(value)

    @field_validator("style")
    @classmethod
    def normalize_style_setting(cls, value: str) -> str:
        return normalize_style(value)

    @field_validator("llm_config")
    @classmethod
    def normalize_llm_config_setting(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        return normalize_llm_config(value) if value is not None else None


class SubAgentUpdateRequest(BaseModel):
    """Request model for updating a sub-agent."""

    name: str | None = None
    description: str | None = None
    system_prompt: str | None = None
    llm_config: dict[str, Any] | None = None
    icon: str | None = None
    icon_type: str | None = None
    icon_color: str | None = None
    animation_type: str | None = None
    enable_planning: bool | None = None
    enable_reflection: bool | None = None
    voice: str | None = None
    style: str | None = None
    custom_instructions: str | None = None
    tool_assignments: list[str] | None = None
    knowledge_bases: list[str] | None = Field(default=None, description="List of KB IDs for retrieval")

    @field_validator("voice")
    @classmethod
    def normalize_voice_setting(cls, value: str | None) -> str | None:
        return normalize_voice(value) if value is not None else None

    @field_validator("style")
    @classmethod
    def normalize_style_setting(cls, value: str | None) -> str | None:
        return normalize_style(value) if value is not None else None

    @field_validator("llm_config")
    @classmethod
    def normalize_llm_config_setting(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        return normalize_llm_config(value) if value is not None else None


class SubAgentResponse(BaseModel):
    """Response model for sub-agent operations.

    ``display_name`` is server-resolved (tenant override → decorator
    label → humanized class name). See
    :mod:`framework.agents.display_name`.
    """

    id: str  # Sub-agent UUID (cleaner API - maps from agent_id in database)
    name: str
    display_name: str
    description: str
    icon: str | None
    icon_type: str | None = None  # heroicon, custom, provider, emoji, url
    icon_url: str | None = None  # URL to custom SVG if icon_type is custom/provider
    icon_display: str | None = None  # Display value for the icon
    icon_color: str | None = None
    is_system_agent: bool
    implementation_type: str
    created_by_user_id: str | None  # Auth0 user ID
    tool_count: int
    enable_planning: bool
    enable_reflection: bool
    voice: str
    style: str
    tool_assignments: list[str] | None
    knowledge_bases: list[str]
    created_at: str
    updated_at: str


async def _build_sub_agent_response(
    agent: AgentConfig,
    kb_ids: list[str],
    *,
    tenant_override: str | None | _Sentinel = _UNSET,
) -> SubAgentResponse:
    """Build a consistent SubAgentResponse from an AgentConfig + resolved KB IDs.

    ``tenant_override`` is read from ``tenant_config.agent_display_names``
    when not supplied — pass the resolved value (or ``None``) when calling
    in a batch so each row doesn't repeat the lookup.
    """
    if isinstance(tenant_override, _Sentinel):
        tenant_override = await get_agent_display_name_override(agent.name)
    icon_metadata = IconResolver.get_icon_metadata(
        icon=agent.icon,
        icon_type=agent.icon_type,
        icon_color=agent.icon_color,
    )
    display_name = await resolve_agent_display_name(
        name=agent.name,
        decorator_label=getattr(agent, "label", None),
        tenant_override=tenant_override,
    )
    return SubAgentResponse(
        id=agent.id,
        name=agent.name,
        display_name=display_name,
        description=agent.description or "",
        icon=icon_metadata.get("icon"),
        icon_type=icon_metadata.get("type"),
        icon_url=icon_metadata.get("url"),
        icon_display=icon_metadata.get("display"),
        icon_color=agent.icon_color,
        is_system_agent=agent.implementation_type == "system",
        implementation_type=agent.implementation_type,
        created_by_user_id=agent.created_by_user_id,
        tool_count=agent.tool_count,
        enable_planning=agent.enable_planning,
        enable_reflection=agent.enable_reflection,
        voice=agent.voice,
        style=agent.style,
        tool_assignments=(agent.metadata or {}).get("tool_assignments", []),
        knowledge_bases=kb_ids,
        created_at=agent.created_at.isoformat(),
        updated_at=agent.updated_at.isoformat(),
    )


async def _require_sub_agent_control_plane_admin(current_user: Auth0User) -> None:
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for sub-agent changes.")


async def _require_user_or_sub_agent_control_plane_admin(current_principal: Auth0User) -> None:
    """Allow normal users, or M2M principals with tenant-admin scope."""
    if current_principal.principal_type == "user":
        return
    await _require_sub_agent_control_plane_admin(current_principal)


async def _require_related_sub_agent(parent_agent_id: str, subagent_id: str) -> AgentConfig:
    """Require that a sub-agent belongs to the parent route scope."""
    try:
        return await SubAgentService.require_sub_agent(parent_agent_id, subagent_id)
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e


async def _get_parent_and_runtime_sub_agent(parent_agent_id: str, subagent_id: str):
    """Load a parent runtime agent and one sub-agent through the parent's scoped registry."""
    parent_agent = await get_agent_by_id(parent_agent_id)
    sub_agent = await require_sub_agent(parent_agent, subagent_id)
    return parent_agent, sub_agent


@router.get("", response_model=list[SubAgentResponse])
async def list_sub_agents(
    id: str = Path(..., description="Parent agent ID"),
    current_user: Auth0User = Depends(get_current_principal),
):
    """
    List all sub-agents for a parent agent.

    Returns system sub-agents + tenant's custom sub-agents.
    System sub-agents have implementation_type='system' (is_system_agent derived from this).
    """
    try:
        await _require_user_or_sub_agent_control_plane_admin(current_user)
        await get_agent_by_id(id)
        db = await get_database()
        sub_agents = await SubAgentService.list_sub_agents(
            parent_agent_id=id,
            include_system_agents=True,
        )

        kb_id_lists = await asyncio.gather(
            *(db.get_knowledge_bases(a.id) for a in sub_agents),
            return_exceptions=True,
        )

        # Read the full override map once so the N response builds skip
        # individual lookups.
        overrides = await get_agent_display_name_overrides()

        result: list[SubAgentResponse] = []
        for agent, kb_ids in zip(sub_agents, kb_id_lists, strict=True):
            if isinstance(kb_ids, Exception):
                logger.warning(f"Failed to load KB IDs for sub-agent '{agent.id}': {kb_ids}")
                kb_ids = []
            result.append(
                await _build_sub_agent_response(
                    agent,
                    kb_ids,
                    tenant_override=overrides.get(agent.name),
                )
            )
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing sub-agents: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to list sub-agents") from e


@router.post("", response_model=SubAgentResponse, status_code=status.HTTP_201_CREATED)
async def create_sub_agent(
    request: SubAgentCreateRequest,
    id: str = Path(..., description="Parent agent ID"),
    current_user: Auth0User = Depends(get_current_principal),
):
    """
    Create a new user sub-agent.

    Creates a dynamic sub-agent without requiring Python code.
    """
    try:
        await _require_sub_agent_control_plane_admin(current_user)
        created = await SubAgentService.create_sub_agent(
            parent_agent_id=id,
            user_id=current_user.auth0_user_id,
            name=request.name,
            description=request.description,
            system_prompt=request.system_prompt,
            llm_config=request.llm_config,
            icon=request.icon,
            icon_type=request.icon_type,
            icon_color=request.icon_color,
            animation_type=request.animation_type,
            enable_planning=request.enable_planning,
            enable_reflection=request.enable_reflection,
            voice=request.voice,
            style=request.style,
            custom_instructions=request.custom_instructions,
            tool_assignments=request.tool_assignments,
            knowledge_bases=request.knowledge_bases,
        )

        from app.endpoints.shared import get_agent_registry

        registry = get_agent_registry()
        await registry.invalidate_cache(id)
        tool_registry.invalidate_tenant_state()

        db = await get_database()
        kb_ids = await db.get_knowledge_bases(created.id)
        return await _build_sub_agent_response(created, kb_ids)
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e),
        ) from e
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating sub-agent: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to create sub-agent") from e


@router.get("/{subagent_id}", response_model=SubAgentResponse)
async def get_sub_agent(
    id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    current_user: Auth0User = Depends(get_current_principal),
):
    """
    Get sub-agent details.
    """
    try:
        await _require_user_or_sub_agent_control_plane_admin(current_user)
        db = await get_database()
        agent = await _require_related_sub_agent(id, subagent_id)

        kb_ids = await db.get_knowledge_bases(agent.id)
        return await _build_sub_agent_response(agent, kb_ids)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting sub-agent: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get sub-agent") from e


@router.get("/{subagent_id}/config")
async def get_sub_agent_config(
    id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    current_user: Auth0User = Depends(get_current_principal),
):
    """
    Get complete sub-agent configuration (tenant-aware).

    Returns detailed configuration including LLM settings, capabilities, and tool assignments.
    """
    try:
        await _require_user_or_sub_agent_control_plane_admin(current_user)
        _, sub_agent = await _get_parent_and_runtime_sub_agent(id, subagent_id)

        db = await get_database()
        kb_ids = await db.get_knowledge_bases(subagent_id)

        sub_config = sub_agent.config
        return {
            "name": sub_agent.name,
            "description": sub_agent.description,
            "icon": sub_agent.icon,
            "llm_config": config_to_dict(sub_config.llm_config),
            "system_prompt": sub_agent.system_prompt,
            "custom_instructions": sub_config.custom_instructions,
            "max_turns": sub_config.max_turns,
            "voice": sub_config.voice,
            "style": sub_config.style,
            "enable_planning": sub_config.enable_planning,
            "enable_reflection": sub_config.enable_reflection,
            "max_reflection_attempts": sub_config.max_reflection_attempts,
            "knowledge_bases": kb_ids,
            "tool_count": len(sub_agent.list_tools()),
            "sub_agent_count": len(sub_agent.list_sub_agents()),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting sub-agent config: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get sub-agent config") from e


@router.patch("/{subagent_id}", response_model=SubAgentResponse)
async def update_sub_agent(
    request: SubAgentUpdateRequest,
    id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    current_user: Auth0User = Depends(get_current_principal),
):
    """
    Update a sub-agent.

    Can only update user sub-agents (not system sub-agents).
    """
    try:
        await _require_sub_agent_control_plane_admin(current_user)
        updated = await SubAgentService.update_sub_agent(
            agent_id=subagent_id,
            updates=request.model_dump(exclude_none=True),
            parent_agent_id=id,
        )

        if not updated:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sub-agent not found")

        from app.endpoints.shared import get_agent_registry

        registry = get_agent_registry()
        await registry.invalidate_cache(id)
        await registry.invalidate_cache(subagent_id)
        tool_registry.invalidate_tenant_state()

        db = await get_database()
        kb_ids = await db.get_knowledge_bases(updated.id)
        return await _build_sub_agent_response(updated, kb_ids)
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e)) from e
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating sub-agent: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to update sub-agent") from e


@router.delete("/{subagent_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_sub_agent(
    id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    current_user: Auth0User = Depends(get_current_principal),
):
    """
    Delete a sub-agent.

    Can only delete user sub-agents (not system sub-agents).
    """
    try:
        await _require_sub_agent_control_plane_admin(current_user)
        success = await SubAgentService.delete_sub_agent(
            agent_id=subagent_id,
            parent_agent_id=id,
        )

        if not success:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sub-agent not found")

        # Invalidate cache
        from app.endpoints.shared import get_agent_registry

        registry = get_agent_registry()
        await registry.invalidate_cache(id)
        await registry.invalidate_cache(subagent_id)

        return None
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e)) from e
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting sub-agent: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to delete sub-agent") from e


@router.get("/{subagent_id}/tools")
async def list_subagent_tools(
    id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    current_user: Auth0User = Depends(get_current_principal),
):
    """
    List tools assigned to a sub-agent.

    Returns only the tools directly assigned to this sub-agent.
    """
    try:
        await _require_user_or_sub_agent_control_plane_admin(current_user)
        _, sub_agent = await _get_parent_and_runtime_sub_agent(id, subagent_id)

        return sub_agent.tool_manager.list_tools(format="api")

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing sub-agent tools: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to list sub-agent tools") from e


class ToolAssignmentRequest(BaseModel):
    """Request to assign a tool to a sub-agent."""

    tool_identifier: str = Field(..., description="Tool ID to assign")


@router.post("/{subagent_id}/tools")
async def assign_tool_to_subagent(
    request: ToolAssignmentRequest,
    id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    current_user: Auth0User = Depends(get_current_principal),
):
    """
    Assign an existing tool to a sub-agent.

    The tool must exist on the parent agent (MainAgent).
    """
    try:
        await _require_sub_agent_control_plane_admin(current_user)
        agent, sub_agent = await _get_parent_and_runtime_sub_agent(id, subagent_id)

        try:
            uuid.UUID(request.tool_identifier)
        except (ValueError, TypeError):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Tool '{request.tool_identifier}' not found on parent agent",
            ) from None
        tool = agent.tool_manager.get_tool_by_id(request.tool_identifier)
        if not tool:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Tool '{request.tool_identifier}' not found on parent agent",
            )

        # Check if already assigned
        if sub_agent.tool_manager.has_tool_id(tool.id):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=f"Tool '{tool.name}' already assigned to sub-agent"
            )

        # Assign tool to sub-agent
        sub_agent.register_tool(tool)

        # Update tool_assignments in database metadata
        db = await get_database()
        sub_agent_config = await db.get_agent(subagent_id)
        if sub_agent_config:
            metadata = sub_agent_config.metadata or {}
            tool_assignments = metadata.get("tool_assignments", [])
            if tool.name not in tool_assignments:
                tool_assignments.append(tool.name)
                metadata["tool_assignments"] = tool_assignments
                await db.update_agent(subagent_id, {"metadata": metadata, "tool_count": len(tool_assignments)})

        # Invalidate tenant tool state so next agent creation picks up new assignments
        tool_registry.invalidate_tenant_state()

        logger.info(f"Assigned tool '{tool.name}' to sub-agent '{subagent_id}'")
        return {"message": f"Tool '{tool.name}' assigned successfully", "tool_name": tool.name}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error assigning tool to sub-agent: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to assign tool") from e


@router.delete("/{subagent_id}/tools/{tool_identifier}")
async def remove_tool_from_subagent(
    id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    tool_identifier: str = Path(..., description="Tool ID"),
    current_user: Auth0User = Depends(get_current_principal),
):
    """
    Remove a tool assignment from a sub-agent.

    This doesn't delete the tool, just removes it from the sub-agent.
    """
    try:
        await _require_sub_agent_control_plane_admin(current_user)
        _, sub_agent = await _get_parent_and_runtime_sub_agent(id, subagent_id)

        try:
            uuid.UUID(tool_identifier)
        except (ValueError, TypeError):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Tool '{tool_identifier}' not found on sub-agent",
            ) from None
        tool = sub_agent.tool_manager.get_tool_by_id(tool_identifier)
        if not tool:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"Tool '{tool_identifier}' not found on sub-agent"
            )

        # Remove tool from sub-agent
        success = sub_agent.tool_manager.remove_tool(tool.name)
        if not success:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"Tool '{tool_identifier}' not assigned to sub-agent"
            )

        # Update tool_assignments in database metadata
        db = await get_database()
        sub_agent_config = await db.get_agent(subagent_id)
        if sub_agent_config:
            metadata = sub_agent_config.metadata or {}
            tool_assignments = metadata.get("tool_assignments", [])
            if tool.name in tool_assignments:
                tool_assignments.remove(tool.name)
                metadata["tool_assignments"] = tool_assignments
                await db.update_agent(subagent_id, {"metadata": metadata, "tool_count": len(tool_assignments)})

        # Invalidate tenant tool state so next agent creation picks up the removal
        tool_registry.invalidate_tenant_state()

        logger.info(f"Removed tool '{tool.name}' from sub-agent '{subagent_id}'")
        return None

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error removing tool from sub-agent: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to remove tool") from e


@router.get("/{subagent_id}/available-tools")
async def get_available_tools(
    id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    current_user: Auth0User = Depends(get_current_principal),
):
    """
    Get catalog of parent-agent tools available for assignment to sub-agent.
    """
    try:
        await _require_user_or_sub_agent_control_plane_admin(current_user)
        parent_agent, _ = await _get_parent_and_runtime_sub_agent(id, subagent_id)
        tools = [tool for tool in parent_agent.tool_manager.list_tools(format="api") if tool.get("role") == "tool"]

        # Get current tool assignments for this sub-agent
        db = await get_database()
        agent = await db.get_agent(subagent_id)

        current_assignments = []
        if agent and agent.metadata:
            current_assignments = agent.metadata.get("tool_assignments", [])

        # Mark which tools are currently assigned
        for tool in tools:
            tool["is_assigned"] = tool["name"] in current_assignments

        return {
            "tools": tools,
            "total": len(tools),
            "assigned_count": len(current_assignments),
            "scope": "parent_agent",
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting available tools: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get available tools") from e
