"""
Agent Management Endpoints.

This module contains endpoints for managing agents, tools, and sub-agents:
- GET agent info, config, and listings
- POST to register tools and sub-agents
- DELETE to remove tools and sub-agents
"""

from typing import List
from fastapi import APIRouter, HTTPException, Path

from .shared import (
    AgentInfo, ToolInfo, SubAgentInfo, AgentInfoResponse, ToolInfoResponse, 
    SubAgentInfoResponse, AgentConfigResponse, SubAgentConfigResponse,
    ToolRegistrationRequest, SubAgentRegistrationRequest, SubAgentToolRegistrationRequest,
    get_agent_by_id, get_agent_registry, logger
)
from framework.agents.sub_agent import SubAgent

# Create router
router = APIRouter(prefix="/agent", tags=["agent-management"])

# =============================================================================
# AGENT MANAGEMENT
# =============================================================================

@router.get("/{agent_id}", response_model=AgentInfo)
async def get_agent_info(
    agent_id: str = Path(..., description="The agent ID")
):
    """Get basic information about an agent."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Get counts
        tool_count = len(agent.list_tools()) if hasattr(agent, 'list_tools') else 0
        sub_agent_count = len(agent.list_sub_agents()) if hasattr(agent, 'list_sub_agents') else 0
        
        # Get capabilities from agent config
        capabilities = {
            "retrieval": getattr(agent.config, 'enable_retrieval', False),
            "planning": getattr(agent.config, 'enable_planning', False),
            "reasoning": getattr(agent.config, 'enable_reasoning', False),
            "reflection": getattr(agent.config, 'enable_reflection', False)
        }
        
        return AgentInfo(
            id=agent_id,  # Use the agent_id from the URL path
            name=agent.name,
            description=getattr(agent, 'description', None),
            icon=getattr(agent, 'icon', None),
            tool_count=tool_count,
            sub_agent_count=sub_agent_count,
            capabilities=capabilities
        )
    except HTTPException:
        # Re-raise HTTPExceptions (like 404) without wrapping
        raise
    except Exception as e:
        logger.error(f"Error getting agent info: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/", response_model=List[AgentInfo])
async def list_agents():
    """List all registered agents."""
    try:
        registry = get_agent_registry()
        agents_info = []
        for agent_id, agent in registry.list_all():
            tool_count = len(agent.list_tools()) if hasattr(agent, 'list_tools') else 0
            sub_agent_count = len(agent.list_sub_agents()) if hasattr(agent, 'list_sub_agents') else 0
            capabilities = {
                "retrieval": getattr(agent.config, 'enable_retrieval', False),
                "planning": getattr(agent.config, 'enable_planning', False),
                "reasoning": getattr(agent.config, 'enable_reasoning', False),
                "reflection": getattr(agent.config, 'enable_reflection', False)
            }
            agents_info.append(AgentInfo(
                id=agent_id,
                name=agent.name,
                description=getattr(agent, 'description', None),
                icon=getattr(agent, 'icon', None),
                tool_count=tool_count,
                sub_agent_count=sub_agent_count,
                capabilities=capabilities
            ))
        return agents_info
    except Exception as e:
        logger.error(f"Error listing agents: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.delete("/{agent_id}")
async def remove_agent(
    agent_id: str = Path(..., description="The agent ID")
):
    """Remove an agent from the registry."""
    try:
        from .shared import get_agent_registry
        registry = get_agent_registry()
        
        if not registry.get_by_id(agent_id):
            raise HTTPException(status_code=404, detail=f"Agent with ID '{agent_id}' not found")
        
        registry.remove(agent_id)
        return {"message": f"Agent '{agent_id}' removed successfully"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error removing agent: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/{agent_id}/config", response_model=AgentConfigResponse)
async def get_agent_config(agent_id: str) -> AgentConfigResponse:
    """Get complete agent configuration."""
    agent = get_agent_by_id(agent_id)
    
    def config_to_dict(config_obj):
        """Convert config object to dict, handling both dict and object types."""
        if isinstance(config_obj, dict):
            return config_obj
        elif hasattr(config_obj, '__dict__'):
            return {k: v for k, v in config_obj.__dict__.items() if not k.startswith('_')}
        else:
            return {}
    
    return AgentConfigResponse(
        name=agent.name,
        description=getattr(agent, 'description', None),
        icon=getattr(agent, 'icon', None),
        llm_config=config_to_dict(getattr(agent, 'llm_config', {})),
        system_prompt=getattr(agent, 'system_prompt', ''),
        custom_instructions=getattr(agent, 'custom_instructions', None),
        additional_context=getattr(agent, 'additional_context', None),
        examples=getattr(agent, 'examples', None),
        max_turns=getattr(agent, 'max_turns', 10),
        enable_planning=getattr(agent, 'enable_planning', False),
        enable_reasoning=getattr(agent, 'enable_reasoning', False),
        enable_reflection=getattr(agent, 'enable_reflection', False),
        enable_retrieval=getattr(agent, 'enable_retrieval', False),
        max_reflection_attempts=getattr(agent, 'max_reflection_attempts', 3),
        planning_config=config_to_dict(getattr(agent, 'planning_config', {})),
        reasoning_config=config_to_dict(getattr(agent, 'reasoning_config', {})),
        reflection_config=config_to_dict(getattr(agent, 'reflection_config', {})),
        retrieval_config=config_to_dict(getattr(agent, 'retrieval_config', {})),
        knowledge_bases=getattr(agent, 'knowledge_bases', None),
        tool_count=len(agent.get_tools()) if hasattr(agent, 'get_tools') else 0,
        sub_agent_count=len(agent.get_sub_agents()) if hasattr(agent, 'get_sub_agents') else 0
    )

# =============================================================================
# TOOL MANAGEMENT
# =============================================================================

@router.get("/{agent_id}/tools", response_model=List[ToolInfo])
async def list_tools(
    agent_id: str = Path(..., description="The agent ID")
):
    """List all tools available to an agent.
    
    For MasterAgent: Returns all centrally registered tools from the global tool registry.
    For other agents: Returns tools specifically registered to that agent.
    
    This reflects the centralized tool architecture where most tools are registered 
    to MasterAgent during application startup.
    """
    try:
        agent = get_agent_by_id(agent_id)
        logger.debug(f"Listing tools for agent: {agent.name}")
        
        # Use the API format to get data matching ToolInfo model
        tools_api = agent.tool_manager.list_tools(format="api")
        
        # Convert to ToolInfo objects
        tools = [ToolInfo(**tool_dict) for tool_dict in tools_api]
        
        logger.debug(f"Agent '{agent.name}' has {len(tools)} tools available")
        return tools
    except HTTPException:
        # Re-raise HTTPExceptions (like 404) without wrapping
        raise
    except Exception as e:
        logger.error(f"Error listing tools for agent {agent_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/{agent_id}/tools/{tool_identifier}")
async def get_tool_info(
    agent_id: str = Path(..., description="The agent ID"),
    tool_identifier: str = Path(..., description="The tool ID or name")
):
    """Get detailed information about a specific tool."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Get the tool object using either ID or name
        tool = agent.tool_manager.get_tool_by_identifier(tool_identifier)
        
        if not tool:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")
        
        # Get the tool definition which contains the parameters
        tool_definition = tool.get_tool_definition()
        parameters = tool_definition.get("function", {}).get("parameters", {})
        
        return ToolInfoResponse(
            id=getattr(tool, 'id', tool.name),  # Use ID if available, fallback to name
            name=tool.name,
            description=tool.description or "",
            parameters=parameters,
            group=getattr(tool, 'group', None),
            tags=getattr(tool, 'tags', []),
            examples=tool.get_examples()
        )
    except HTTPException:
        # Re-raise HTTPExceptions (like 404) without wrapping
        raise
    except Exception as e:
        logger.error(f"Error getting tool info: {e}")
        raise HTTPException(status_code=500, detail=str(e))

# =============================================================================
# SUB-AGENT MANAGEMENT
# =============================================================================

@router.get("/{agent_id}/subagents", response_model=List[SubAgentInfo])
async def list_sub_agents(
    agent_id: str = Path(..., description="The agent ID")
):
    """List all sub-agents available to an agent."""
    try:
        agent = get_agent_by_id(agent_id)
        
        sub_agents = []
        agent_sub_agents = agent.get_sub_agents()
        for sub_agent in agent_sub_agents:
            # Get tool schema from sub-agent if available
            tool_schema = {}
            if hasattr(sub_agent, 'get_tool_definition'):
                try:
                    tool_definition = sub_agent.get_tool_definition()
                    tool_schema = tool_definition.get("function", {}).get("parameters", {})
                except Exception:
                    tool_schema = {}
            
            sub_agents.append(SubAgentInfo(
                id=getattr(sub_agent, 'id', sub_agent.name),  # Fallback to name for backward compatibility
                name=sub_agent.name,
                description=getattr(sub_agent, 'description', None),
                icon=getattr(sub_agent, 'icon', None),
                tool_schema=tool_schema
            ))
        
        return sub_agents
    except HTTPException:
        # Re-raise HTTPExceptions (like 404) without wrapping
        raise
    except Exception as e:
        logger.error(f"Error listing sub-agents: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/{agent_id}/subagents/{subagent_id}")
async def get_sub_agent_info(
    agent_id: str = Path(..., description="The agent ID"),
    subagent_id: str = Path(..., description="The sub-agent ID")
):
    """Get detailed information about a specific sub-agent."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Find the sub-agent using ID
        sub_agent = agent.get_sub_agent_by_identifier(subagent_id)
        
        if not sub_agent:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")
        
        # Get tool schema from sub-agent if available
        tool_schema = {}
        if hasattr(sub_agent, 'get_tool_definition'):
            try:
                tool_definition = getattr(sub_agent, 'get_tool_definition')()
                tool_schema = tool_definition.get("function", {}).get("parameters", {})
            except Exception:
                tool_schema = {}
        
        return SubAgentInfoResponse(
            id=getattr(sub_agent, 'id', sub_agent.name),  # Fallback to name for backward compatibility
            name=sub_agent.name,
            description=getattr(sub_agent, 'description', None),
            icon=getattr(sub_agent, 'icon', None),
            tool_schema=tool_schema
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting sub-agent info: {e}")
        raise HTTPException(status_code=500, detail=str(e))

# =============================================================================
# TOOL REGISTRATION
# =============================================================================

@router.post("/{agent_id}/tools")
async def register_tool(
    request: ToolRegistrationRequest,
    agent_id: str = Path(..., description="The agent ID")
):
    """Register a new tool with an agent."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Import Tool class
        from framework.tools.tool import Tool
        
        # Create tool instance
        tool = Tool(
            name=request.name,
            description=request.description,
            function_code=request.function_code,
            tags=request.tags,
            group=request.group
        )
        
        # Register with agent
        agent.register_tool(tool)
        
        return {"message": f"Tool '{request.name}' registered successfully with agent '{agent_id}'"}
    except Exception as e:
        logger.error(f"Error registering tool: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.delete("/{agent_id}/tools/{tool_identifier}")
async def unregister_tool(
    agent_id: str = Path(..., description="The agent ID"),
    tool_identifier: str = Path(..., description="The tool ID or name")
):
    """Unregister a tool from an agent."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Get the tool first to find its name for removal
        tool = agent.tool_manager.get_tool_by_identifier(tool_identifier)
        if not tool:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")
        
        # Remove tool from agent using its name (internal storage key)
        success = agent.tool_manager.remove_tool(tool.name)
        
        if success:
            return {"message": f"Tool '{tool.name}' unregistered successfully from agent '{agent_id}'"}
        else:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error unregistering tool: {e}")
        raise HTTPException(status_code=500, detail=str(e))

# =============================================================================
# SUB-AGENT DYNAMIC CREATION
# =============================================================================

def create_dynamic_sub_agent(request: SubAgentRegistrationRequest) -> SubAgent:
    """
    Create a SubAgent instance from frontend configuration.
    
    This function creates a sub-agent on-the-fly based on the configuration
    provided by the frontend, mimicking what the @sub_agent decorator does.
    
    Args:
        request: SubAgentRegistrationRequest with configuration
        
    Returns:
        SubAgent instance ready for registration
    """
    # Create dynamic class (mimics @sub_agent decorator behavior)
    class DynamicSubAgent(SubAgent):
        pass
    
    # Instantiate with all the configuration from frontend
    return DynamicSubAgent(
        name=request.name,
        description=request.description,
        icon=request.icon,
        llm_config=request.llm_config,
        enable_retrieval=request.enable_retrieval,
        enable_planning=request.enable_planning,
        enable_reasoning=request.enable_reasoning,
        enable_reflection=request.enable_reflection
    )

# =============================================================================
# SUB-AGENT REGISTRATION
# =============================================================================

@router.post("/{agent_id}/subagents")
async def register_sub_agent(
    request: SubAgentRegistrationRequest,
    agent_id: str = Path(..., description="The agent ID")
):
    """Register a sub-agent with an agent (registry-based or dynamic creation)."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # DETECTION LOGIC: llm_config presence indicates dynamic creation
        if request.llm_config:
            # Dynamic creation mode - create sub-agent from frontend config
            sub_agent = create_dynamic_sub_agent(request)
            logger.info(f"Created dynamic sub-agent '{request.name}' with config: {request.llm_config}")
        else:
            # Registry lookup mode - existing behavior
            registry = get_agent_registry()
            sub_agent = registry.get_by_name(request.name)
            if not sub_agent:
                raise HTTPException(status_code=404, detail=f"Sub-agent '{request.name}' not found in registry")
            logger.info(f"Retrieved sub-agent '{request.name}' from registry")
        
        # Common registration path (unchanged)
        agent.register_sub_agent(sub_agent)
        
        return {"message": f"Sub-agent '{request.name}' registered successfully with agent '{agent_id}'"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error registering sub-agent: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.delete("/{agent_id}/subagents/{subagent_id}")
async def unregister_sub_agent(
    agent_id: str = Path(..., description="The agent ID"),
    subagent_id: str = Path(..., description="The sub-agent ID")
):
    """Unregister a sub-agent from an agent."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Find the sub-agent first
        sub_agent = agent.get_sub_agent_by_identifier(subagent_id)
        if not sub_agent:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")
        
        # Remove sub-agent from agent using its name (internal storage key)
        if sub_agent.name in agent._sub_agents:
            del agent._sub_agents[sub_agent.name]
            return {"message": f"Sub-agent '{sub_agent.name}' unregistered successfully from agent '{agent_id}'"}
        else:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error unregistering sub-agent: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/{agent_id}/subagents/{subagent_id}/tools")
async def get_subagent_tools(agent_id: str, subagent_id: str) -> List[ToolInfo]:
    """Get tools available to a specific sub-agent.
    
    Sub-agents inherit all tools from their master agent plus any sub-agent specific tools.
    This reflects the centralized tool architecture where most tools are registered to MasterAgent.
    """
    try:
        logger.debug(f"Getting sub-agent tools for agent_id={agent_id}, subagent_id={subagent_id}")
        agent = get_agent_by_id(agent_id)
        logger.debug(f"Found agent: {agent.name}")
        
        # Find the sub-agent using ID
        sub_agent = agent.get_sub_agent_by_identifier(subagent_id)
        logger.debug(f"Sub-agent found: {sub_agent is not None}")
        
        if not sub_agent:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")
        
        logger.debug(f"Sub-agent name: {sub_agent.name}")
        
        # Start with tools inherited from master agent (the centralized tool repository)
        inherited_tools = []
        inherited_tool_ids = set()
        
        if hasattr(agent, 'tool_manager') and agent.tool_manager:
            try:
                logger.debug(f"Getting inherited tools from master agent '{agent.name}'")
                inherited_tools_api = agent.tool_manager.list_tools(format="api")
                inherited_tools = [ToolInfo(**tool_dict) for tool_dict in inherited_tools_api]
                inherited_tool_ids = {tool.id for tool in inherited_tools if hasattr(tool, 'id')}
                logger.debug(f"Sub-agent inherits {len(inherited_tools)} tools from master agent")
            except Exception as master_error:
                logger.warning(f"Failed to get inherited tools from master agent: {master_error}")
                inherited_tools = []
        
        # Add any sub-agent specific tools (avoiding duplicates)
        subagent_specific_tools = []
        if hasattr(sub_agent, 'tool_manager') and sub_agent.tool_manager:
            try:
                logger.debug(f"Getting sub-agent specific tools")
                subagent_tools_api = sub_agent.tool_manager.list_tools(format="api")
                for tool_dict in subagent_tools_api:
                    tool = ToolInfo(**tool_dict)
                    # Only add if not already inherited (avoid duplicates)
                    if not hasattr(tool, 'id') or tool.id not in inherited_tool_ids:
                        subagent_specific_tools.append(tool)
                logger.debug(f"Sub-agent has {len(subagent_specific_tools)} specific tools")
            except Exception as subagent_error:
                logger.warning(f"Failed to get sub-agent specific tools: {subagent_error}")
                subagent_specific_tools = []
        
        # Combine inherited tools + sub-agent specific tools
        all_tools = inherited_tools + subagent_specific_tools
        
        logger.debug(f"Returning {len(all_tools)} total tools for sub-agent {subagent_id} "
                    f"({len(inherited_tools)} inherited + {len(subagent_specific_tools)} specific)")
        return all_tools
        
    except HTTPException:
        # Re-raise HTTPExceptions (like 404) without wrapping
        raise
    except Exception as e:
        logger.error(f"Error getting sub-agent tools: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/{agent_id}/subagents/{subagent_id}/tools")
async def register_subagent_tool(
    request: SubAgentToolRegistrationRequest,
    agent_id: str = Path(..., description="The agent ID"),
    subagent_id: str = Path(..., description="The sub-agent ID")
):
    """Register an existing tool with a sub-agent.
    
    This endpoint registers existing tools (from the master agent) to sub-agents.
    For creating new tools for sub-agents, use the separate tool creation endpoint.
    """
    try:
        agent = get_agent_by_id(agent_id)
        
        # Find the sub-agent using ID
        sub_agent = agent.get_sub_agent_by_identifier(subagent_id)
        
        if not sub_agent:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")
        
        # Look up the existing tool from the master agent
        tool = agent.tool_manager.get_tool_by_identifier(request.tool_identifier)
        
        if not tool:
            raise HTTPException(status_code=404, detail=f"Tool '{request.tool_identifier}' not found on master agent")
        
        # Check if tool is already registered to sub-agent
        if sub_agent.tool_manager.has_tool_id(tool.id):
            raise HTTPException(status_code=400, detail=f"Tool '{tool.name}' is already registered to sub-agent '{subagent_id}'")
        
        # Register the existing tool instance with sub-agent
        sub_agent.register_tool(tool)
        
        return {"message": f"Tool '{tool.name}' registered successfully with sub-agent '{subagent_id}'"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error registering tool to sub-agent: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/{agent_id}/subagents/{subagent_id}/tools/create")
async def create_subagent_tool(
    request: ToolRegistrationRequest,
    agent_id: str = Path(..., description="The agent ID"),
    subagent_id: str = Path(..., description="The sub-agent ID")
):
    """Create a new tool and register it with a sub-agent.
    
    This endpoint creates brand new tools specifically for sub-agents.
    For registering existing tools to sub-agents, use the main tools endpoint.
    """
    try:
        agent = get_agent_by_id(agent_id)
        
        # Find the sub-agent using ID
        sub_agent = agent.get_sub_agent_by_identifier(subagent_id)
        
        if not sub_agent:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")
        
        # Import Tool class
        from framework.tools.tool import Tool
        
        # Create tool instance
        tool = Tool(
            name=request.name,
            description=request.description,
            function_code=request.function_code,
            tags=request.tags,
            group=request.group
        )
        
        # Register with sub-agent (SubAgent inherits register_tool from Agent)
        sub_agent.register_tool(tool)
        
        return {"message": f"Tool '{request.name}' created and registered successfully with sub-agent '{subagent_id}'"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating tool for sub-agent: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.delete("/{agent_id}/subagents/{subagent_id}/tools/{tool_identifier}")
async def unregister_subagent_tool(
    agent_id: str = Path(..., description="The agent ID"),
    subagent_id: str = Path(..., description="The sub-agent ID"),
    tool_identifier: str = Path(..., description="The tool ID or name")
):
    """Unregister a tool from a sub-agent."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Find the sub-agent using ID
        sub_agent = agent.get_sub_agent_by_identifier(subagent_id)
        
        if not sub_agent:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")
        
        # Get the tool first to find its name for removal
        tool = sub_agent.tool_manager.get_tool_by_identifier(tool_identifier)
        if not tool:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found on sub-agent '{subagent_id}'")
        
        # Remove tool from sub-agent using its name (internal storage key)
        success = sub_agent.tool_manager.remove_tool(tool.name)
        
        if success:
            return {"message": f"Tool '{tool.name}' unregistered successfully from sub-agent '{subagent_id}'"}
        else:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found on sub-agent '{subagent_id}'")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error unregistering tool from sub-agent: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/{agent_id}/subagents/{subagent_id}/config", response_model=SubAgentConfigResponse)
async def get_subagent_config(agent_id: str, subagent_id: str) -> SubAgentConfigResponse:
    """Get complete sub-agent configuration."""
    agent = get_agent_by_id(agent_id)
    
    def config_to_dict(config_obj):
        """Convert config object to dict, handling both dict and object types."""
        if isinstance(config_obj, dict):
            return config_obj
        elif hasattr(config_obj, '__dict__'):
            return {k: v for k, v in config_obj.__dict__.items() if not k.startswith('_')}
        else:
            return {}
    
    # Find the sub-agent using either ID or name
    sub_agent = agent.get_sub_agent_by_identifier(subagent_id)
    
    if not sub_agent:
        raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")
    
    return SubAgentConfigResponse(
        name=sub_agent.name,
        description=getattr(sub_agent, 'description', None),
        icon=getattr(sub_agent, 'icon', None),
        llm_config=config_to_dict(getattr(sub_agent, 'llm_config', {})),
        system_prompt=getattr(sub_agent, 'system_prompt', ''),
        custom_instructions=getattr(sub_agent, 'custom_instructions', None),
        additional_context=getattr(sub_agent, 'additional_context', None),
        examples=getattr(sub_agent, 'examples', None),
        max_turns=getattr(sub_agent, 'max_turns', 10),
        enable_planning=getattr(sub_agent, 'enable_planning', False),
        enable_reasoning=getattr(sub_agent, 'enable_reasoning', False),
        enable_reflection=getattr(sub_agent, 'enable_reflection', False),
        enable_retrieval=getattr(sub_agent, 'enable_retrieval', False),
        max_reflection_attempts=getattr(sub_agent, 'max_reflection_attempts', 3),
        planning_config=config_to_dict(getattr(sub_agent, 'planning_config', {})),
        reasoning_config=config_to_dict(getattr(sub_agent, 'reasoning_config', {})),
        reflection_config=config_to_dict(getattr(sub_agent, 'reflection_config', {})),
        retrieval_config=config_to_dict(getattr(sub_agent, 'retrieval_config', {})),
        knowledge_bases=getattr(sub_agent, 'knowledge_bases', None),
        tool_count=len(sub_agent.tool_manager.list_tools()) if hasattr(sub_agent, 'tool_manager') else 0,
        sub_agent_count=0  # Sub-agents don't have nested sub-agents
    ) 