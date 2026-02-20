"""
Sub-Agent Management Endpoints

Provides CRUD operations for dynamic sub-agents.
System sub-agents (code-based) are read-only.
"""

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Path, status
from pydantic import BaseModel, Field

from framework.logging.enhanced_logger import get_logger
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.services.subagent_service import SubAgentService
from framework.database.connection import get_database
from framework.registry import global_tool_registry

logger = get_logger()

# Router with authentication required for all routes
router = APIRouter(
    prefix="/agent/{agent_id}/subagents",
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
    enable_retrieval: bool = Field(default=False, description="Enable retrieval capability")
    enable_reflection: bool = Field(default=False, description="Enable reflection capability")
    custom_instructions: str | None = Field(None, description="Custom instructions")
    tool_assignments: list[str] | None = Field(default=None, description="List of tool names to assign")
    knowledge_bases: list[str] | None = Field(default=None, description="List of KB names for retrieval")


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
    enable_retrieval: bool | None = None
    enable_reflection: bool | None = None
    custom_instructions: str | None = None
    tool_assignments: list[str] | None = None
    knowledge_bases: list[str] | None = None


class SubAgentResponse(BaseModel):
    """Response model for sub-agent operations."""
    
    id: str  # Sub-agent UUID (cleaner API - maps from agent_id in database)
    name: str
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
    enable_retrieval: bool
    enable_reflection: bool
    tool_assignments: list[str] | None
    knowledge_bases: list[str]
    created_at: str
    updated_at: str


@router.get("", response_model=list[SubAgentResponse])
async def list_sub_agents(
    agent_id: str = Path(..., description="Parent agent ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """
    List all sub-agents for a parent agent.
    
    Returns system sub-agents + tenant's custom sub-agents.
    System sub-agents have implementation_type='system' (is_system_agent derived from this).
    """
    try:
        from framework.utils.icon_resolver import IconResolver
        
        db = await get_database()
        sub_agents = await SubAgentService.list_sub_agents(
            parent_agent_id=agent_id,
            include_system_agents=True,
        )
        
        result = []
        for agent in sub_agents:
            # Resolve icon metadata
            icon_metadata = IconResolver.get_icon_metadata(
                icon=agent.icon,
                icon_type=getattr(agent, 'icon_type', None),
                icon_color=getattr(agent, 'icon_color', None)
            )
            
            # Get KB IDs from junction table
            kb_ids = await db.get_agent_kb_ids(agent.agent_id)
            
            impl_type = getattr(agent, 'implementation_type', 'system')
            result.append(SubAgentResponse(
                id=agent.agent_id,  # Map agent_id to id for cleaner API
                name=agent.name,
                description=agent.description or "",
                icon=icon_metadata.get("icon"),
                icon_type=icon_metadata.get("type"),
                icon_url=icon_metadata.get("url"),
                icon_display=icon_metadata.get("display"),
                icon_color=getattr(agent, 'icon_color', None),
                is_system_agent=impl_type == 'system',  # Derived from implementation_type
                implementation_type=impl_type,
                created_by_user_id=getattr(agent, 'created_by_user_id', None),
                tool_count=agent.tool_count,
                enable_planning=agent.enable_planning,
                enable_retrieval=agent.enable_retrieval,
                enable_reflection=agent.enable_reflection,
                tool_assignments=agent.metadata.get('tool_assignments', []) if agent.metadata else [],
                knowledge_bases=kb_ids,
                created_at=agent.created_at.isoformat(),
                updated_at=agent.updated_at.isoformat(),
            ))
        
        return result
    except Exception as e:
        logger.error(f"Error listing sub-agents: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to list sub-agents: {str(e)}"
        )


@router.post("", response_model=SubAgentResponse, status_code=status.HTTP_201_CREATED)
async def create_sub_agent(
    request: SubAgentCreateRequest,
    agent_id: str = Path(..., description="Parent agent ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Create a new user sub-agent.
    
    Creates a dynamic sub-agent without requiring Python code.
    """
    try:
        created = await SubAgentService.create_sub_agent(
            parent_agent_id=agent_id,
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
            enable_retrieval=request.enable_retrieval,
            enable_reflection=request.enable_reflection,
            custom_instructions=request.custom_instructions,
            tool_assignments=request.tool_assignments,
            knowledge_bases=request.knowledge_bases,
        )
        
        # Invalidate agent cache so new sub-agent is loaded
        from app.endpoints.shared import get_agent_registry
        registry = get_agent_registry()
        await registry.invalidate_cache(agent_id)
        # Invalidate tenant tool state in case tool_assignments were included
        global_tool_registry.invalidate_tenant_state()

        # Get KB IDs from junction table
        db = await get_database()
        kb_ids = await db.get_agent_kb_ids(created.agent_id)
        
        impl_type = getattr(created, 'implementation_type', 'user')
        return SubAgentResponse(
            id=created.agent_id,  # Map agent_id to id for cleaner API
            name=created.name,
            description=created.description or "",
            icon=created.icon,
            icon_type=getattr(created, 'icon_type', None),
            icon_color=getattr(created, 'icon_color', None),
            is_system_agent=impl_type == 'system',  # Derived from implementation_type
            implementation_type=impl_type,
            created_by_user_id=getattr(created, 'created_by_user_id', None),
            tool_count=created.tool_count,
            enable_planning=created.enable_planning,
            enable_retrieval=created.enable_retrieval,
            enable_reflection=created.enable_reflection,
            tool_assignments=created.metadata.get('tool_assignments', []) if created.metadata else [],
            knowledge_bases=kb_ids,
            created_at=created.created_at.isoformat(),
            updated_at=created.updated_at.isoformat(),
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e),
        )
    except Exception as e:
        logger.error(f"Error creating sub-agent: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to create sub-agent: {str(e)}"
        )


@router.get("/{subagent_id}", response_model=SubAgentResponse)
async def get_sub_agent(
    agent_id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Get sub-agent details.
    """
    try:
        db = await get_database()
        agent = await db.get_agent(subagent_id)
        
        if not agent:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Sub-agent not found"
            )
        
        from framework.utils.icon_resolver import IconResolver
        
        # Resolve icon metadata
        icon_metadata = IconResolver.get_icon_metadata(
            icon=agent.icon,
            icon_type=getattr(agent, 'icon_type', None),
            icon_color=getattr(agent, 'icon_color', None)
        )
        
        # Get KB IDs from junction table
        kb_ids = await db.get_agent_kb_ids(agent.agent_id)
        
        impl_type = getattr(agent, 'implementation_type', 'system')
        return SubAgentResponse(
            id=agent.agent_id,  # Map agent_id to id for cleaner API
            name=agent.name,
            description=agent.description or "",
            icon=icon_metadata.get("icon"),
            icon_type=icon_metadata.get("type"),
            icon_url=icon_metadata.get("url"),
            icon_display=icon_metadata.get("display"),
            icon_color=getattr(agent, 'icon_color', None),
            is_system_agent=impl_type == 'system',  # Derived from implementation_type
            implementation_type=impl_type,
            created_by_user_id=getattr(agent, 'created_by_user_id', None),
            tool_count=agent.tool_count,
            enable_planning=agent.enable_planning,
            enable_retrieval=agent.enable_retrieval,
            enable_reflection=agent.enable_reflection,
            tool_assignments=agent.metadata.get('tool_assignments', []) if agent.metadata else [],
            knowledge_bases=kb_ids,
            created_at=agent.created_at.isoformat(),
            updated_at=agent.updated_at.isoformat(),
        )
    except Exception as e:
        logger.error(f"Error getting sub-agent: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get sub-agent: {str(e)}"
        )


@router.get("/{subagent_id}/config")
async def get_sub_agent_config(
    agent_id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Get complete sub-agent configuration (tenant-aware).
    
    Returns detailed configuration including LLM settings, capabilities, and tool assignments.
    """
    try:
        from app.endpoints.shared import get_agent_by_id, get_sub_agent_by_id
        
        # Get parent agent
        parent_agent = await get_agent_by_id(agent_id)
        
        # Get sub-agent instance
        sub_agent = await get_sub_agent_by_id(parent_agent, subagent_id)
        if not sub_agent:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Sub-agent {subagent_id} not found"
            )
        
        # Helper to convert config objects to dicts
        def config_to_dict(config_obj):
            if isinstance(config_obj, dict):
                return config_obj
            elif hasattr(config_obj, "__dict__"):
                return {k: v for k, v in config_obj.__dict__.items() if not k.startswith("_")}
            else:
                return {}
        
        # Get KB IDs from junction table
        db = await get_database()
        kb_ids = await db.get_agent_kb_ids(subagent_id)
        
        # Build config response matching AgentConfigResponse structure
        config = {
            "name": sub_agent.name,
            "description": getattr(sub_agent, "description", None),
            "icon": getattr(sub_agent, "icon", None),
            "llm_config": config_to_dict(getattr(sub_agent, "llm_config", {})),
            "system_prompt": getattr(sub_agent, "system_prompt", ""),
            "custom_instructions": getattr(sub_agent, "custom_instructions", None),
            "examples": getattr(sub_agent, "examples", None),
            "max_turns": getattr(sub_agent, "max_turns", 10),
            "enable_planning": getattr(sub_agent, "enable_planning", False),
            "enable_reflection": getattr(sub_agent, "enable_reflection", False),
            "enable_retrieval": getattr(sub_agent, "enable_retrieval", False),
            "max_reflection_attempts": getattr(sub_agent, "max_reflection_attempts", 3),
            "planning_config": config_to_dict(getattr(sub_agent, "planning_config", {})),
            "reflection_config": config_to_dict(getattr(sub_agent, "reflection_config", {})),
            "retrieval_config": config_to_dict(getattr(sub_agent, "retrieval_config", {})),
            "knowledge_bases": kb_ids,
            "tool_count": len(sub_agent.get_tools()) if hasattr(sub_agent, "get_tools") else 0,
            "sub_agent_count": len(sub_agent.get_sub_agents()) if hasattr(sub_agent, "get_sub_agents") else 0,
        }
        
        return config
    except Exception as e:
        logger.error(f"Error getting sub-agent config: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get sub-agent config: {str(e)}"
        )


@router.patch("/{subagent_id}", response_model=SubAgentResponse)
async def update_sub_agent(
    request: SubAgentUpdateRequest,
    agent_id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Update a sub-agent.
    
    Can only update user sub-agents (not system sub-agents).
    """
    try:
        # Build updates dict (only include non-None fields)
        updates = {}
        for key, value in request.model_dump(exclude_none=True).items():
            updates[key] = value
        
        updated = await SubAgentService.update_sub_agent(
            agent_id=subagent_id,
            updates=updates,
        )
        
        if not updated:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Sub-agent not found"
            )
        
        # Invalidate cache
        from app.endpoints.shared import get_agent_registry
        registry = get_agent_registry()
        await registry.invalidate_cache(agent_id)
        await registry.invalidate_cache(subagent_id)
        # Invalidate tenant tool state in case tool_assignments changed
        global_tool_registry.invalidate_tenant_state()

        # Get KB IDs from junction table
        db = await get_database()
        kb_ids = await db.get_agent_kb_ids(updated.agent_id)
        
        impl_type = getattr(updated, 'implementation_type', 'user')
        return SubAgentResponse(
            id=updated.agent_id,  # Map agent_id to id for cleaner API
            name=updated.name,
            description=updated.description or "",
            icon=updated.icon,
            is_system_agent=impl_type == 'system',  # Derived from implementation_type
            implementation_type=impl_type,
            created_by_user_id=getattr(updated, 'created_by_user_id', None),
            tool_count=updated.tool_count,
            enable_planning=updated.enable_planning,
            enable_retrieval=updated.enable_retrieval,
            enable_reflection=updated.enable_reflection,
            tool_assignments=updated.metadata.get('tool_assignments', []) if updated.metadata else [],
            knowledge_bases=kb_ids,
            created_at=updated.created_at.isoformat(),
            updated_at=updated.updated_at.isoformat(),
        )
    except PermissionError as e:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(e)
        )
    except Exception as e:
        logger.error(f"Error updating sub-agent: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to update sub-agent: {str(e)}"
        )


@router.delete("/{subagent_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_sub_agent(
    agent_id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Delete a sub-agent.
    
    Can only delete user sub-agents (not system sub-agents).
    """
    try:
        success = await SubAgentService.delete_sub_agent(
            agent_id=subagent_id,
        )
        
        if not success:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Sub-agent not found"
            )
        
        # Invalidate cache
        from app.endpoints.shared import get_agent_registry
        registry = get_agent_registry()
        await registry.invalidate_cache(agent_id)
        await registry.invalidate_cache(subagent_id)
        
        return None
    except PermissionError as e:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(e)
        )
    except Exception as e:
        logger.error(f"Error deleting sub-agent: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to delete sub-agent: {str(e)}"
        )


@router.get("/{subagent_id}/tools")
async def list_subagent_tools(
    agent_id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """
    List tools assigned to a sub-agent.
    
    Returns only the tools directly assigned to this sub-agent.
    """
    try:
        from app.endpoints.shared import get_agent_by_id, get_sub_agent_by_id
        
        # Get parent agent
        agent = await get_agent_by_id(agent_id)
        
        # Get sub-agent
        sub_agent = await get_sub_agent_by_id(agent, subagent_id)
        if not sub_agent:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Sub-agent {subagent_id} not found"
            )
        
        # Get tools from sub-agent's tool manager
        tools = []
        if hasattr(sub_agent, "tool_manager") and sub_agent.tool_manager:
            tool_dicts = sub_agent.tool_manager.list_tools(format="api")
            tools = tool_dicts
        
        return tools
        
    except Exception as e:
        logger.error(f"Error listing sub-agent tools: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to list sub-agent tools: {str(e)}"
        )


class ToolAssignmentRequest(BaseModel):
    """Request to assign a tool to a sub-agent."""
    tool_identifier: str = Field(..., description="Tool ID to assign")


@router.post("/{subagent_id}/tools")
async def assign_tool_to_subagent(
    request: ToolAssignmentRequest,
    agent_id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Assign an existing tool to a sub-agent.
    
    The tool must exist on the parent agent (MainAgent).
    """
    try:
        from app.endpoints.shared import get_agent_by_id, get_sub_agent_by_id
        
        # Get parent agent
        agent = await get_agent_by_id(agent_id)
        
        # Get sub-agent
        sub_agent = await get_sub_agent_by_id(agent, subagent_id)
        if not sub_agent:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Sub-agent {subagent_id} not found"
            )
        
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
                detail=f"Tool '{request.tool_identifier}' not found on parent agent"
            )
        
        # Check if already assigned
        if sub_agent.tool_manager.has_tool_id(tool.id):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Tool '{tool.name}' already assigned to sub-agent"
            )
        
        # Assign tool to sub-agent
        sub_agent.register_tool(tool)
        
        # Update tool_assignments in database metadata
        db = await get_database()
        sub_agent_config = await db.get_agent(subagent_id)
        if sub_agent_config:
            metadata = sub_agent_config.metadata or {}
            tool_assignments = metadata.get('tool_assignments', [])
            if tool.name not in tool_assignments:
                tool_assignments.append(tool.name)
                metadata['tool_assignments'] = tool_assignments
                await db.update_agent(subagent_id, {'metadata': metadata, 'tool_count': len(tool_assignments)})
        
        # Invalidate tenant tool state so next agent creation picks up new assignments
        global_tool_registry.invalidate_tenant_state()

        logger.info(f"Assigned tool '{tool.name}' to sub-agent '{subagent_id}'")
        return {"message": f"Tool '{tool.name}' assigned successfully", "tool_name": tool.name}
        
    except Exception as e:
        logger.error(f"Error assigning tool to sub-agent: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to assign tool: {str(e)}"
        )


@router.delete("/{subagent_id}/tools/{tool_identifier}")
async def remove_tool_from_subagent(
    agent_id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    tool_identifier: str = Path(..., description="Tool ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Remove a tool assignment from a sub-agent.
    
    This doesn't delete the tool, just removes it from the sub-agent.
    """
    try:
        from app.endpoints.shared import get_agent_by_id, get_sub_agent_by_id
        
        # Get parent agent
        agent = await get_agent_by_id(agent_id)
        
        # Get sub-agent
        sub_agent = await get_sub_agent_by_id(agent, subagent_id)
        if not sub_agent:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Sub-agent {subagent_id} not found"
            )
        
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
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Tool '{tool_identifier}' not found on sub-agent"
            )
        
        # Remove tool from sub-agent
        success = sub_agent.tool_manager.remove_tool(tool.name)
        if not success:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Tool '{tool_identifier}' not assigned to sub-agent"
            )
        
        # Update tool_assignments in database metadata
        db = await get_database()
        sub_agent_config = await db.get_agent(subagent_id)
        if sub_agent_config:
            metadata = sub_agent_config.metadata or {}
            tool_assignments = metadata.get('tool_assignments', [])
            if tool.name in tool_assignments:
                tool_assignments.remove(tool.name)
                metadata['tool_assignments'] = tool_assignments
                await db.update_agent(subagent_id, {'metadata': metadata, 'tool_count': len(tool_assignments)})
        
        # Invalidate tenant tool state so next agent creation picks up the removal
        global_tool_registry.invalidate_tenant_state()

        logger.info(f"Removed tool '{tool.name}' from sub-agent '{subagent_id}'")
        return None
        
    except Exception as e:
        logger.error(f"Error removing tool from sub-agent: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to remove tool: {str(e)}"
        )


@router.get("/{subagent_id}/available-tools")
async def get_available_tools(
    agent_id: str = Path(..., description="Parent agent ID"),
    subagent_id: str = Path(..., description="Sub-agent ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Get catalog of available tools for assignment to sub-agent.
    
    Returns all tools from global registry with metadata.
    """
    try:
        tools = await SubAgentService.get_available_tools()
        
        # Get current tool assignments for this sub-agent
        db = await get_database()
        agent = await db.get_agent(subagent_id)
        
        current_assignments = []
        if agent and agent.metadata:
            current_assignments = agent.metadata.get('tool_assignments', [])
        
        # Mark which tools are currently assigned
        for tool in tools:
            tool['is_assigned'] = tool['name'] in current_assignments
        
        return {
            "tools": tools,
            "total": len(tools),
            "assigned_count": len(current_assignments),
        }
    except Exception as e:
        logger.error(f"Error getting available tools: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get available tools: {str(e)}"
        )

