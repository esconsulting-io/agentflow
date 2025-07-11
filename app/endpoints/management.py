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
    ToolRegistrationRequest, SubAgentRegistrationRequest,
    get_agent_by_id, logger
)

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
    except Exception as e:
        logger.error(f"Error getting agent info: {e}")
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
    """List all tools available to an agent."""
    try:
        agent = get_agent_by_id(agent_id)
        
        tools = []
        agent_tools = agent.get_tools()
        for tool in agent_tools:
            tools.append(ToolInfo(
                name=tool.name,
                description=getattr(tool, 'description', None),
                parameters=getattr(tool, 'parameters', {}),
                group=getattr(tool, 'group', None),
                tags=getattr(tool, 'tags', [])
            ))
        
        return tools
    except Exception as e:
        logger.error(f"Error listing tools: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/{agent_id}/tools/{tool_name}")
async def get_tool_info(
    agent_id: str = Path(..., description="The agent ID"),
    tool_name: str = Path(..., description="The tool name")
):
    """Get detailed information about a specific tool."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Find the tool
        tool = None
        tools = agent.get_tools()
        for t in tools:
            if t.name == tool_name:
                tool = t
                break
        
        if not tool:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_name}' not found")
        
        return ToolInfoResponse(
            name=tool.name,
            description=getattr(tool, 'description', None),
            parameters=getattr(tool, 'parameters', {}),
            group=getattr(tool, 'group', None),
            tags=getattr(tool, 'tags', []),
            examples=getattr(tool, 'examples', [])
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting tool info: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/{agent_id}/tools")
async def register_tool(
    tool_request: ToolRegistrationRequest,
    agent_id: str = Path(..., description="The agent ID")
):
    """Register a new tool with an agent."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Check if tool already exists
        existing_tools = agent.get_tools()
        for tool in existing_tools:
            if tool.name == tool_request.name:
                raise HTTPException(
                    status_code=400, 
                    detail=f"Tool '{tool_request.name}' already exists"
                )
        
        # Create tool from function code
        # Note: This is a simplified version - in production you'd want 
        # proper sandboxing and validation
        try:
            # Create a namespace for the tool function
            namespace = {}
            exec(tool_request.function_code, namespace)
            
            # Find the function (assume it's the first non-builtin function)
            func = None
            for name, obj in namespace.items():
                if callable(obj) and not name.startswith('__'):
                    func = obj
                    break
            
            if not func:
                raise ValueError("No callable function found in code")
            
            # Create tool instance
            from framework.tools.tool import Tool
            tool = Tool(
                name=tool_request.name,
                description=tool_request.description,
                function=func,
                parameters=tool_request.parameters,
                tags=tool_request.tags,
                group=tool_request.group
            )
            
            # Add to agent using the tool manager
            agent.register_tool(tool)
            
            return {"message": f"Tool '{tool_request.name}' registered successfully"}
            
        except Exception as e:
            raise HTTPException(
                status_code=400, 
                detail=f"Error creating tool from code: {str(e)}"
            )
            
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error registering tool: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.delete("/{agent_id}/tools/{tool_name}")
async def remove_tool(
    agent_id: str = Path(..., description="The agent ID"),
    tool_name: str = Path(..., description="The tool name")
):
    """Remove a tool from an agent."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Remove from tool manager
        try:
            if hasattr(agent.tool_manager, 'remove_tool'):
                success = agent.tool_manager.remove_tool(tool_name)
                if not success:
                    raise HTTPException(status_code=404, detail=f"Tool '{tool_name}' not found")
            else:
                # Check if tool exists first
                tools = agent.get_tools()
                found = any(tool.name == tool_name for tool in tools)
                if not found:
                    raise HTTPException(status_code=404, detail=f"Tool '{tool_name}' not found")
                raise HTTPException(status_code=501, detail=f"Tool removal not implemented for {tool_name}")
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error removing tool: {e}")
            raise HTTPException(status_code=500, detail=f"Failed to remove tool: {str(e)}")
        
        return {"message": f"Tool '{tool_name}' removed successfully"}
            
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error removing tool: {e}")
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
            sub_agents.append(SubAgentInfo(
                name=sub_agent.name,
                description=getattr(sub_agent, 'description', None),
                icon=getattr(sub_agent, 'icon', None),
                tool_schema=getattr(sub_agent, 'tool_schema', {})
            ))
        
        return sub_agents
    except Exception as e:
        logger.error(f"Error listing sub-agents: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/{agent_id}/subagents/{sub_name}")
async def get_sub_agent_info(
    agent_id: str = Path(..., description="The agent ID"),
    sub_name: str = Path(..., description="The sub-agent name")
):
    """Get detailed information about a specific sub-agent."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Find the sub-agent
        sub_agent = None
        agent_sub_agents = agent.get_sub_agents()
        for sa in agent_sub_agents:
            if sa.name == sub_name:
                sub_agent = sa
                break
        
        if not sub_agent:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{sub_name}' not found")
        
        return SubAgentInfoResponse(
            name=sub_agent.name,
            description=getattr(sub_agent, 'description', None),
            icon=getattr(sub_agent, 'icon', None),
            tool_schema=getattr(sub_agent, 'tool_schema', {})
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting sub-agent info: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/{agent_id}/subagents")
async def register_sub_agent(
    sub_agent_request: SubAgentRegistrationRequest,
    agent_id: str = Path(..., description="The agent ID")
):
    """Register a new sub-agent with an agent."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Check if sub-agent already exists
        existing_sub_agents = agent.get_sub_agents()
        for sub_agent in existing_sub_agents:
            if sub_agent.name == sub_agent_request.name:
                raise HTTPException(
                    status_code=400, 
                    detail=f"Sub-agent '{sub_agent_request.name}' already exists"
                )
        
        # Create sub-agent instance
        from framework.agents.sub_agent import SubAgent
        sub_agent = SubAgent(
            name=sub_agent_request.name,
            description=sub_agent_request.description,
            icon=sub_agent_request.icon,
            llm_config=sub_agent_request.llm_config,
            enable_retrieval=sub_agent_request.enable_retrieval,
            enable_planning=sub_agent_request.enable_planning,
            enable_reasoning=sub_agent_request.enable_reasoning,
            enable_reflection=sub_agent_request.enable_reflection
        )
        
        # Register with agent
        agent.register_sub_agent(sub_agent)
        
        return {"message": f"Sub-agent '{sub_agent_request.name}' registered successfully"}
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error registering sub-agent: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.delete("/{agent_id}/subagents/{sub_name}")
async def remove_sub_agent(
    agent_id: str = Path(..., description="The agent ID"),
    sub_name: str = Path(..., description="The sub-agent name")
):
    """Remove a sub-agent from an agent."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Check if sub-agent exists first
        sub_agent_found = False
        agent_sub_agents = agent.get_sub_agents()
        for sa in agent_sub_agents:
            if sa.name == sub_name:
                sub_agent_found = True
                break
        
        if not sub_agent_found:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{sub_name}' not found")
        
        # Remove from internal registry (since Agent class doesn't expose a remove method)
        if hasattr(agent, '_sub_agents') and sub_name in agent._sub_agents:
            del agent._sub_agents[sub_name]
            
            # Also remove from tool manager if it was registered as a tool
            try:
                if hasattr(agent.tool_manager, 'remove_tool'):
                    agent.tool_manager.remove_tool(sub_name)
            except Exception as e:
                logger.warning(f"Could not remove sub-agent tool: {e}")
            
            return {"message": f"Sub-agent '{sub_name}' removed successfully"}
        else:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{sub_name}' not found")
            
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error removing sub-agent: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/{agent_id}/subagents/{subagent_name}/tools")
async def get_subagent_tools(agent_id: str, subagent_name: str) -> List[ToolInfoResponse]:
    """Get tools available to a specific sub-agent."""
    agent = get_agent_by_id(agent_id)
    
    # Find the sub-agent
    sub_agent = None
    agent_sub_agents = agent.get_sub_agents()
    for sa in agent_sub_agents:
        if sa.name == subagent_name:
            sub_agent = sa
            break
    
    if not sub_agent:
        raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_name}' not found")
    
    # Get tools from sub-agent
    tools = []
    sub_agent_tools = sub_agent.get_tools() if hasattr(sub_agent, 'get_tools') else []
    for tool in sub_agent_tools:
        tools.append(ToolInfoResponse(
            name=tool.name,
            description=getattr(tool, 'description', None),
            parameters=getattr(tool, 'parameters', {}),
            group=getattr(tool, 'group', None),
            tags=getattr(tool, 'tags', []),
            examples=getattr(tool, 'examples', [])
        ))
    
    return tools

@router.get("/{agent_id}/subagents/{subagent_name}/config", response_model=SubAgentConfigResponse)
async def get_subagent_config(agent_id: str, subagent_name: str) -> SubAgentConfigResponse:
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
    
    # Find the sub-agent
    sub_agent = None
    agent_sub_agents = agent.get_sub_agents()
    for sa in agent_sub_agents:
        if sa.name == subagent_name:
            sub_agent = sa
            break
    
    if not sub_agent:
        raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_name}' not found")
    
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
        tool_count=len(sub_agent.tools) if hasattr(sub_agent, 'tools') else 0,
        sub_agent_count=0  # Sub-agents don't have nested sub-agents
    ) 