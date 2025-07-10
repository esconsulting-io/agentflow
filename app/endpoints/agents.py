"""
Agent-scoped endpoints for the new Event-based architecture.

All endpoints are scoped to a specific agent using /agent/{agent_id}/... pattern.
"""

import asyncio
import json
import uuid
from typing import Dict, Any, List, Optional, Union

from fastapi import APIRouter, HTTPException, Path, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

# Import framework components
from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.tools.tool import Tool
from framework.models.executable import Event, EventType, EventMetadata
from framework.models.enums import ExecutionType
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger

# Import from parent app
import sys
import os
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

logger = get_logger()

# Create router
router = APIRouter(prefix="/agent", tags=["agents"])

# =============================================================================
# PYDANTIC MODELS
# =============================================================================

class AgentInfo(BaseModel):
    """Agent information response model."""
    id: str
    name: str
    description: Optional[str] = None
    icon: Optional[str] = None
    tool_count: int = 0
    sub_agent_count: int = 0
    capabilities: Dict[str, bool] = Field(default_factory=dict)

class ToolInfo(BaseModel):
    """Tool information response model."""
    name: str
    description: Optional[str] = None
    parameters: Dict[str, Any] = Field(default_factory=dict)
    group: Optional[str] = None
    tags: List[str] = Field(default_factory=list)

class SubAgentInfo(BaseModel):
    """Sub-agent information response model."""
    name: str
    description: Optional[str] = None
    icon: Optional[str] = None
    tool_schema: Dict[str, Any] = Field(default_factory=dict)

class RunRequest(BaseModel):
    """Request model for running agents, tools, or sub-agents."""
    message: str
    stream: bool = True
    verbose: bool = False
    conversation_id: Optional[str] = None
    message_id: Optional[str] = None
    conversation_history: Optional[List[Dict[str, Any]]] = None
    
    # LLM overrides
    model_override: Optional[str] = None
    temperature_override: Optional[float] = None
    max_turns: Optional[int] = None
    
    # Capability overrides
    enable_retrieval: Optional[bool] = None
    enable_planning: Optional[bool] = None
    enable_reasoning: Optional[bool] = None
    enable_reflection: Optional[bool] = None
    max_reflection_attempts: Optional[int] = None

class ChatRequest(BaseModel):
    """Request model for chat endpoints."""
    message: str
    conversation_id: Optional[str] = None
    message_id: Optional[str] = None
    conversation_history: Optional[List[Dict[str, Any]]] = None
    
    # LLM overrides
    model_override: Optional[str] = None
    temperature_override: Optional[float] = None
    max_turns: Optional[int] = None
    
    # Capability overrides
    enable_retrieval: Optional[bool] = None
    enable_planning: Optional[bool] = None
    enable_reasoning: Optional[bool] = None
    enable_reflection: Optional[bool] = None
    max_reflection_attempts: Optional[int] = None

class ToolCallRequest(BaseModel):
    """Request model for calling tools directly."""
    arguments: Dict[str, Any]
    conversation_id: Optional[str] = None
    message_id: Optional[str] = None

class SubAgentCallRequest(BaseModel):
    """Request model for calling sub-agents directly."""
    message: str
    additional_context: str = ""
    conversation_id: Optional[str] = None
    message_id: Optional[str] = None
    conversation_history: Optional[List[Dict[str, Any]]] = None
    
    # LLM overrides
    model_override: Optional[str] = None
    temperature_override: Optional[float] = None
    
    # Capability overrides
    enable_retrieval: Optional[bool] = None
    enable_planning: Optional[bool] = None
    enable_reasoning: Optional[bool] = None
    enable_reflection: Optional[bool] = None

class CapabilityRequest(BaseModel):
    """Request model for capability endpoints."""
    query: str
    conversation_history: Optional[List[Dict[str, Any]]] = None
    call_id: Optional[str] = None
    
    # For reflection
    original_query: Optional[str] = None
    response: Optional[str] = None

class ToolRegistrationRequest(BaseModel):
    """Request model for registering tools."""
    name: str
    description: str
    function_code: str  # Python code for the tool function
    parameters: Dict[str, Any] = Field(default_factory=dict)
    tags: List[str] = Field(default_factory=list)
    group: Optional[str] = None

class SubAgentRegistrationRequest(BaseModel):
    """Request model for registering sub-agents."""
    name: str
    description: str
    icon: Optional[str] = None
    llm_config: Optional[Dict[str, Any]] = None
    enable_retrieval: bool = True
    enable_planning: bool = True
    enable_reasoning: bool = True
    enable_reflection: bool = True

class KnowledgeBaseSearchRequest(BaseModel):
    """Request model for KB search."""
    query: str
    limit: int = 10
    threshold: float = 0.0

# Response Models
class AgentInfoResponse(BaseModel):
    """Response model for agent information."""
    id: str
    name: str
    description: Optional[str] = None
    icon: Optional[str] = None
    tool_count: int = 0
    sub_agent_count: int = 0
    capabilities: Dict[str, bool] = Field(default_factory=dict)


class ToolInfoResponse(BaseModel):
    """Response model for tool information."""
    name: str
    description: Optional[str] = None
    parameters: Dict[str, Any] = Field(default_factory=dict)
    group: Optional[str] = None
    tags: List[str] = Field(default_factory=list)
    examples: Optional[List[Dict[str, Any]]] = Field(default_factory=list)


class SubAgentInfoResponse(BaseModel):
    """Response model for sub-agent information."""
    name: str
    description: Optional[str] = None
    icon: Optional[str] = None
    tool_schema: Dict[str, Any] = Field(default_factory=dict)


class AgentConfigResponse(BaseModel):
    """Response model for agent configuration."""
    name: str
    description: Optional[str]
    icon: Optional[str]
    llm_config: Dict[str, Any]
    system_prompt: str
    custom_instructions: Optional[str]
    additional_context: Optional[Dict[str, Any]]
    examples: Optional[List[Dict[str, Any]]]
    max_turns: int
    enable_planning: bool
    enable_reasoning: bool
    enable_reflection: bool
    enable_retrieval: bool
    max_reflection_attempts: int
    planning_config: Optional[Dict[str, Any]]
    reasoning_config: Optional[Dict[str, Any]]
    reflection_config: Optional[Dict[str, Any]]
    retrieval_config: Optional[Dict[str, Any]]
    knowledge_bases: Optional[List[str]]
    tool_count: int
    sub_agent_count: int


class SubAgentConfigResponse(BaseModel):
    """Response model for subagent configuration."""
    name: str
    description: Optional[str]
    icon: Optional[str]
    llm_config: Dict[str, Any]
    system_prompt: str
    custom_instructions: Optional[str]
    additional_context: Optional[Dict[str, Any]]
    examples: Optional[List[Dict[str, Any]]]
    max_turns: int
    enable_planning: bool
    enable_reasoning: bool
    enable_reflection: bool
    enable_retrieval: bool
    max_reflection_attempts: int
    planning_config: Optional[Dict[str, Any]]
    reasoning_config: Optional[Dict[str, Any]]
    reflection_config: Optional[Dict[str, Any]]
    retrieval_config: Optional[Dict[str, Any]]
    knowledge_bases: Optional[List[str]]
    tool_count: int
    sub_agent_count: int


# Response Models
class AgentListResponse(BaseModel):
    agents: List[AgentInfoResponse]

# =============================================================================
# HELPER FUNCTIONS
# =============================================================================

def get_agent_registry():
    """Get the agent registry from the main app."""
    # Try different ways to import the registry depending on how the app is run
    try:
        from main import agent_registry
        return agent_registry
    except ImportError:
        try:
            from __main__ import agent_registry
            return agent_registry
        except ImportError:
            # If running via uvicorn, try to get from globals
            import sys
            main_module = sys.modules.get('__main__')
            if main_module and hasattr(main_module, 'agent_registry'):
                return main_module.agent_registry
            # Final fallback - this should not happen in normal operation
            raise ImportError("Could not import agent_registry from main module")

def get_agent_by_id(agent_id: str) -> Agent:
    """Get agent by ID or raise HTTPException."""
    registry = get_agent_registry()
    agent = registry.get_by_id(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail=f"Agent with ID '{agent_id}' not found")
    return agent

def create_event_stream_response(event_generator):
    """Create streaming response from Event generator."""
    # Try different ways to import the function depending on how the app is run
    try:
        from main import create_sse_response
        return create_sse_response(event_generator)
    except ImportError:
        try:
            from __main__ import create_sse_response
            return create_sse_response(event_generator)
        except ImportError:
            # If running via uvicorn, try to get from globals
            import sys
            main_module = sys.modules.get('__main__')
            if main_module and hasattr(main_module, 'create_sse_response'):
                return main_module.create_sse_response(event_generator)
            # Final fallback - this should not happen in normal operation
            raise ImportError("Could not import create_sse_response from main module")

def collect_events_to_json(event_generator):
    """Collect all events and return as JSON."""
    async def collect():
        events = []
        async for event in event_generator:
            if isinstance(event, Event):
                events.append({
                    "type": event.type.value,
                    "call_id": event.call_id,
                    "parent_call_id": event.parent_call_id,
                    "root_call_id": event.root_call_id,
                    "content": event.content,
                    "timestamp": event.timestamp.isoformat(),
                    "metadata": {
                        "icon": event.metadata.icon if event.metadata else None,
                        "display_name": event.metadata.display_name if event.metadata else None,
                        "type": event.metadata.type if event.metadata else None,
                        "description": event.metadata.description if event.metadata else None,
                    } if event.metadata else None
                })
        return events
    return collect()

# =============================================================================
# AGENT MANAGEMENT ENDPOINTS
# =============================================================================

@router.get("/{agent_id}", response_model=AgentInfo)
async def get_agent_info(
    agent_id: str = Path(..., description="The agent ID")
):
    """Get metadata for a specific agent."""
    agent = get_agent_by_id(agent_id)
    
    # Get capabilities
    capabilities = {
        "retrieval": agent.config.enable_retrieval,
        "planning": agent.config.enable_planning,
        "reasoning": agent.config.enable_reasoning,
        "reflection": agent.config.enable_reflection,
    }
    
    return AgentInfo(
        id=agent_id,
        name=agent.name,
        description=agent.description,
        icon=agent.icon,
        tool_count=len(agent.list_tools()),
        sub_agent_count=len(agent.list_sub_agents()),
        capabilities=capabilities
    )

@router.delete("/{agent_id}")
async def remove_agent(
    agent_id: str = Path(..., description="The agent ID")
):
    """Remove an agent."""
    registry = get_agent_registry()
    success = registry.remove(agent_id)
    if not success:
        raise HTTPException(status_code=404, detail=f"Agent with ID '{agent_id}' not found")
    
    return {"status": "success", "message": f"Agent '{agent_id}' removed"}

# =============================================================================
# TOOL MANAGEMENT ENDPOINTS
# =============================================================================

@router.get("/{agent_id}/tools", response_model=List[ToolInfo])
async def list_tools(
    agent_id: str = Path(..., description="The agent ID")
):
    """List tools for an agent."""
    agent = get_agent_by_id(agent_id)
    
    tools = []
    for tool in agent.get_tools():
        tools.append(ToolInfo(
            name=tool.name,
            description=tool.description,
            parameters=tool.get_tool_definition().get("function", {}).get("parameters", {}),
            group=getattr(tool, 'group', None),
            tags=getattr(tool, 'tags', [])
        ))
    
    return tools

@router.get("/{agent_id}/tools/{tool_name}")
async def get_tool_info(
    agent_id: str = Path(..., description="The agent ID"),
    tool_name: str = Path(..., description="The tool name")
):
    """Get tool metadata/schema."""
    agent = get_agent_by_id(agent_id)
    
    # Find the tool
    tool = None
    for t in agent.get_tools():
        if t.name == tool_name:
            tool = t
            break
    
    if not tool:
        raise HTTPException(status_code=404, detail=f"Tool '{tool_name}' not found")
    
    return {
        "name": tool.name,
        "description": tool.description,
        "parameters": tool.get_tool_definition().get("function", {}).get("parameters", {}),
        "group": getattr(tool, 'group', None),
        "tags": getattr(tool, 'tags', []),
        "examples": tool.get_examples(),
        "parameter_info": tool.get_parameter_info()
    }

@router.post("/{agent_id}/tools")
async def register_tool(
    tool_request: ToolRegistrationRequest,
    agent_id: str = Path(..., description="The agent ID")
):
    """Register a single tool with secure WASM-based code execution."""
    agent = get_agent_by_id(agent_id)
    
    try:
        # SECURITY: Use integrated secure execution instead of vulnerable exec()
        from framework.tools.tool import extract_function_securely, create_secure_tool_from_code
        
        # Extract function securely for validation
        func = extract_function_securely(
            code=tool_request.function_code,
            function_name=None  # Will auto-detect first function
        )
        
        logger.info(f"Successfully extracted function '{func.__name__}' using secure WASM execution")
        
        # Create secure tool instance with integrated secure execution
        tool = create_secure_tool_from_code(
            name=tool_request.name,
            description=tool_request.description,
            function_code=tool_request.function_code,
            tags=tool_request.tags,
            group=tool_request.group
        )
        
        # Register with agent
        agent.register_tool(tool)
        
        return {
            "status": "success", 
            "message": f"Tool '{tool_request.name}' registered securely using integrated WASM sandbox",
            "function_name": func.__name__
        }
        
    except ImportError as e:
        logger.error(f"Secure execution not available: {e}")
        raise HTTPException(
            status_code=500, 
            detail="Secure code execution not available. Please install wasm_exec or RestrictedPython dependency."
        )
    except ValueError as e:
        logger.error(f"Invalid tool code: {e}")
        raise HTTPException(
            status_code=400, 
            detail=f"Invalid tool code: {str(e)}"
        )
    except Exception as e:
        logger.error(f"Error registering tool: {e}")
        raise HTTPException(status_code=400, detail=f"Failed to register tool: {str(e)}")

@router.delete("/{agent_id}/tools/{tool_name}")
async def remove_tool(
    agent_id: str = Path(..., description="The agent ID"),
    tool_name: str = Path(..., description="The tool name")
):
    """Remove a tool."""
    agent = get_agent_by_id(agent_id)
    
    # Remove from tool manager - using try/except since remove_tool method may not exist
    try:
        if hasattr(agent.tool_manager, 'remove_tool'):
            success = agent.tool_manager.remove_tool(tool_name)
            if not success:
                raise HTTPException(status_code=404, detail=f"Tool '{tool_name}' not found")
        else:
            # Alternative approach if remove_tool doesn't exist
            tools = agent.tool_manager.list_tools()
            found = any(tool.name == tool_name for tool in tools)
            if not found:
                raise HTTPException(status_code=404, detail=f"Tool '{tool_name}' not found")
            # Raise error instead of logging warning - never suppress errors in production
            raise HTTPException(status_code=501, detail=f"Tool removal not implemented for {tool_name}. This is a system limitation that must be addressed.")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error removing tool: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to remove tool: {str(e)}")
    
    return {"status": "success", "message": f"Tool '{tool_name}' removed"}

# =============================================================================
# SUB-AGENT MANAGEMENT ENDPOINTS
# =============================================================================

@router.get("/{agent_id}/subagents", response_model=List[SubAgentInfo])
async def list_sub_agents(
    agent_id: str = Path(..., description="The agent ID")
):
    """List sub-agents for an agent."""
    agent = get_agent_by_id(agent_id)
    
    sub_agents = []
    for sub_agent in agent.get_sub_agents():
        schema = {}
        if hasattr(sub_agent, 'tool_schema'):
            schema = sub_agent.tool_schema.model_json_schema()
        
        sub_agents.append(SubAgentInfo(
            name=sub_agent.name,
            description=sub_agent.description,
            icon=sub_agent.icon,
            tool_schema=schema
        ))
    
    return sub_agents

@router.get("/{agent_id}/subagents/{sub_name}")
async def get_sub_agent_info(
    agent_id: str = Path(..., description="The agent ID"),
    sub_name: str = Path(..., description="The sub-agent name")
):
    """Get sub-agent metadata."""
    agent = get_agent_by_id(agent_id)
    
    # Find the sub-agent
    sub_agent = None
    for sa in agent.get_sub_agents():
        if sa.name == sub_name:
            sub_agent = sa
            break
    
    if not sub_agent:
        raise HTTPException(status_code=404, detail=f"Sub-agent '{sub_name}' not found")
    
    schema = {}
    if hasattr(sub_agent, 'tool_schema'):
        schema = sub_agent.tool_schema.model_json_schema()
    
    return {
        "name": sub_agent.name,
        "description": sub_agent.description,
        "icon": sub_agent.icon,
        "tool_schema": schema,
        "tool_definition": sub_agent.get_tool_definition() if hasattr(sub_agent, 'get_tool_definition') else {}
    }

@router.post("/{agent_id}/subagents")
async def register_sub_agent(
    sub_agent_request: SubAgentRegistrationRequest,
    agent_id: str = Path(..., description="The agent ID")
):
    """Register a single sub-agent."""
    agent = get_agent_by_id(agent_id)
    
    try:
        # Create sub-agent instance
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
        
        return {"status": "success", "message": f"Sub-agent '{sub_agent_request.name}' registered"}
        
    except Exception as e:
        logger.error(f"Error registering sub-agent: {e}")
        raise HTTPException(status_code=400, detail=f"Failed to register sub-agent: {str(e)}")

@router.delete("/{agent_id}/subagents/{sub_name}")
async def remove_sub_agent(
    agent_id: str = Path(..., description="The agent ID"),
    sub_name: str = Path(..., description="The sub-agent name")
):
    """Remove a sub-agent."""
    agent = get_agent_by_id(agent_id)
    
    # Remove from sub-agent registry
    if sub_name in agent._sub_agents:
        del agent._sub_agents[sub_name]
        # Also remove from tool manager if it was registered as a tool
        try:
            if hasattr(agent.tool_manager, 'remove_tool'):
                agent.tool_manager.remove_tool(sub_name)
        except Exception as e:
            logger.warning(f"Could not remove sub-agent tool: {e}")
        return {"status": "success", "message": f"Sub-agent '{sub_name}' removed"}
    else:
        raise HTTPException(status_code=404, detail=f"Sub-agent '{sub_name}' not found")

# =============================================================================
# EXECUTION ENDPOINTS
# =============================================================================

@router.post("/{agent_id}/run")
async def run_agent(
    request: RunRequest,
    agent_id: str = Path(..., description="The agent ID")
):
    """Run full agent (message-based)."""
    agent = get_agent_by_id(agent_id)
    
    # Generate IDs if not provided
    conversation_id = request.conversation_id or f"conv_{uuid.uuid4().hex[:8]}"
    message_id = request.message_id or f"msg_{uuid.uuid4().hex[:8]}"
    
    # Build kwargs
    kwargs = {}
    if request.model_override:
        kwargs['model_override'] = request.model_override
    if request.temperature_override is not None:
        kwargs['temperature_override'] = request.temperature_override
    if request.max_turns is not None:
        kwargs['max_turns'] = request.max_turns
    if request.enable_retrieval is not None:
        kwargs['enable_retrieval'] = request.enable_retrieval
    if request.enable_planning is not None:
        kwargs['enable_planning'] = request.enable_planning
    if request.enable_reasoning is not None:
        kwargs['enable_reasoning'] = request.enable_reasoning
    if request.enable_reflection is not None:
        kwargs['enable_reflection'] = request.enable_reflection
    if request.max_reflection_attempts is not None:
        kwargs['max_reflection_attempts'] = request.max_reflection_attempts
    
    # Create event generator
    event_generator = agent.run(
        input=request.message,
        stream=request.stream,
        verbose=request.verbose,
        conversation_id=conversation_id,
        message_id=message_id,
        conversation_history=request.conversation_history or [],
        **kwargs
    )
    
    if request.stream:
        return create_event_stream_response(event_generator)
    else:
        return await collect_events_to_json(event_generator)

@router.post("/{agent_id}/chat")
async def chat_with_agent(
    request: ChatRequest,
    agent_id: str = Path(..., description="The agent ID")
):
    """Blocking response (chat-style)."""
    agent = get_agent_by_id(agent_id)
    
    # Generate IDs if not provided
    conversation_id = request.conversation_id or f"conv_{uuid.uuid4().hex[:8]}"
    message_id = request.message_id or f"msg_{uuid.uuid4().hex[:8]}"
    
    # Build kwargs
    kwargs = {}
    if request.model_override:
        kwargs['model_override'] = request.model_override
    if request.temperature_override is not None:
        kwargs['temperature_override'] = request.temperature_override
    if request.max_turns is not None:
        kwargs['max_turns'] = request.max_turns
    if request.enable_retrieval is not None:
        kwargs['enable_retrieval'] = request.enable_retrieval
    if request.enable_planning is not None:
        kwargs['enable_planning'] = request.enable_planning
    if request.enable_reasoning is not None:
        kwargs['enable_reasoning'] = request.enable_reasoning
    if request.enable_reflection is not None:
        kwargs['enable_reflection'] = request.enable_reflection
    if request.max_reflection_attempts is not None:
        kwargs['max_reflection_attempts'] = request.max_reflection_attempts
    
    # Create event generator (non-streaming)
    event_generator = agent.run(
        input=request.message,
        stream=False,
        verbose=False,
        conversation_id=conversation_id,
        message_id=message_id,
        conversation_history=request.conversation_history or [],
        **kwargs
    )
    
    return await collect_events_to_json(event_generator)

@router.post("/{agent_id}/achat")
async def async_chat_with_agent(
    request: ChatRequest,
    agent_id: str = Path(..., description="The agent ID")
):
    """Async token-level stream."""
    agent = get_agent_by_id(agent_id)
    
    # Generate IDs if not provided
    conversation_id = request.conversation_id or f"conv_{uuid.uuid4().hex[:8]}"
    message_id = request.message_id or f"msg_{uuid.uuid4().hex[:8]}"
    
    # Build kwargs
    kwargs = {}
    if request.model_override:
        kwargs['model_override'] = request.model_override
    if request.temperature_override is not None:
        kwargs['temperature_override'] = request.temperature_override
    if request.max_turns is not None:
        kwargs['max_turns'] = request.max_turns
    if request.enable_retrieval is not None:
        kwargs['enable_retrieval'] = request.enable_retrieval
    if request.enable_planning is not None:
        kwargs['enable_planning'] = request.enable_planning
    if request.enable_reasoning is not None:
        kwargs['enable_reasoning'] = request.enable_reasoning
    if request.enable_reflection is not None:
        kwargs['enable_reflection'] = request.enable_reflection
    if request.max_reflection_attempts is not None:
        kwargs['max_reflection_attempts'] = request.max_reflection_attempts
    
    # Create event generator (streaming)
    event_generator = agent.run(
        input=request.message,
        stream=True,
        verbose=True,
        conversation_id=conversation_id,
        message_id=message_id,
        conversation_history=request.conversation_history or [],
        **kwargs
    )
    
    return create_event_stream_response(event_generator)

@router.post("/{agent_id}/tools/{tool_name}/run")
async def run_tool_directly(
    request: ToolCallRequest,
    agent_id: str = Path(..., description="The agent ID"),
    tool_name: str = Path(..., description="The tool name")
):
    """Run tool directly."""
    agent = get_agent_by_id(agent_id)
    
    # Generate IDs if not provided
    conversation_id = request.conversation_id or f"conv_{uuid.uuid4().hex[:8]}"
    message_id = request.message_id or f"msg_{uuid.uuid4().hex[:8]}"
    
    try:
        # Call the tool directly
        event_generator = agent.call_tool(
            tool_or_name=tool_name,
            arguments=request.arguments,
            context=None  # Will create minimal context
        )
        
        return await collect_events_to_json(event_generator)
        
    except Exception as e:
        logger.error(f"Error running tool '{tool_name}': {e}")
        raise HTTPException(status_code=400, detail=f"Failed to run tool: {str(e)}")

@router.post("/{agent_id}/subagents/{sub_name}/run")
async def run_sub_agent_directly(
    request: SubAgentCallRequest,
    agent_id: str = Path(..., description="The agent ID"),
    sub_name: str = Path(..., description="The sub-agent name")
):
    """Run sub-agent directly."""
    agent = get_agent_by_id(agent_id)
    
    # Generate IDs if not provided
    conversation_id = request.conversation_id or f"conv_{uuid.uuid4().hex[:8]}"
    message_id = request.message_id or f"msg_{uuid.uuid4().hex[:8]}"
    
    try:
        # Get the sub-agent
        if sub_name not in agent._sub_agents:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{sub_name}' not found")
        
        sub_agent = agent._sub_agents[sub_name]
        
        # Build kwargs
        kwargs = {}
        if request.model_override:
            kwargs['model_override'] = request.model_override
        if request.temperature_override is not None:
            kwargs['temperature_override'] = request.temperature_override
        if request.enable_retrieval is not None:
            kwargs['enable_retrieval'] = request.enable_retrieval
        if request.enable_planning is not None:
            kwargs['enable_planning'] = request.enable_planning
        if request.enable_reasoning is not None:
            kwargs['enable_reasoning'] = request.enable_reasoning
        if request.enable_reflection is not None:
            kwargs['enable_reflection'] = request.enable_reflection
        
        # Call the sub-agent directly using its run method
        event_generator = sub_agent.run(
            input=request.message,
            stream=False,
            verbose=False,
            conversation_id=conversation_id,
            message_id=message_id,
            conversation_history=request.conversation_history or [],
            **kwargs
        )
        
        return await collect_events_to_json(event_generator)
        
    except Exception as e:
        logger.error(f"Error running sub-agent '{sub_name}': {e}")
        raise HTTPException(status_code=400, detail=f"Failed to run sub-agent: {str(e)}")

# =============================================================================
# DIRECT CALL ENDPOINTS
# =============================================================================

@router.post("/{agent_id}/call_tool/{tool_name}")
async def call_tool_directly(
    request: ToolCallRequest,
    agent_id: str = Path(..., description="The agent ID"),
    tool_name: str = Path(..., description="The tool name")
):
    """Voluntary tool call."""
    return await run_tool_directly(request, agent_id, tool_name)

@router.post("/{agent_id}/call_subagent/{sub_name}")
async def call_sub_agent_directly(
    request: SubAgentCallRequest,
    agent_id: str = Path(..., description="The agent ID"),
    sub_name: str = Path(..., description="The sub-agent name")
):
    """Voluntary sub-agent call."""
    return await run_sub_agent_directly(request, agent_id, sub_name)

# =============================================================================
# CAPABILITY ENDPOINTS
# =============================================================================

@router.post("/{agent_id}/capability/retrieve")
async def call_retrieval_capability(
    request: CapabilityRequest,
    agent_id: str = Path(..., description="The agent ID")
):
    """Call internal retrieval tool."""
    agent = get_agent_by_id(agent_id)
    
    try:
        event_generator = agent.retrieve(
            query=request.query,
            conversation_history=request.conversation_history or [],
            call_id=request.call_id
        )
        
        return await collect_events_to_json(event_generator)
        
    except Exception as e:
        logger.error(f"Error calling retrieval capability: {e}")
        raise HTTPException(status_code=400, detail=f"Failed to call retrieval: {str(e)}")

@router.post("/{agent_id}/capability/plan")
async def call_planning_capability(
    request: CapabilityRequest,
    agent_id: str = Path(..., description="The agent ID")
):
    """Call planner."""
    agent = get_agent_by_id(agent_id)
    
    try:
        event_generator = agent.plan(
            query=request.query,
            conversation_history=request.conversation_history or [],
            call_id=request.call_id
        )
        
        return await collect_events_to_json(event_generator)
        
    except Exception as e:
        logger.error(f"Error calling planning capability: {e}")
        raise HTTPException(status_code=400, detail=f"Failed to call planning: {str(e)}")

@router.post("/{agent_id}/capability/reason")
async def call_reasoning_capability(
    request: CapabilityRequest,
    agent_id: str = Path(..., description="The agent ID")
):
    """Call LLM to draft a response."""
    agent = get_agent_by_id(agent_id)
    
    try:
        event_generator = agent.reason(
            query=request.query,
            conversation_history=request.conversation_history or [],
            call_id=request.call_id
        )
        
        return await collect_events_to_json(event_generator)
        
    except Exception as e:
        logger.error(f"Error calling reasoning capability: {e}")
        raise HTTPException(status_code=400, detail=f"Failed to call reasoning: {str(e)}")

@router.post("/{agent_id}/capability/reflect")
async def call_reflection_capability(
    request: CapabilityRequest,
    agent_id: str = Path(..., description="The agent ID")
):
    """Run reflection / critique logic."""
    agent = get_agent_by_id(agent_id)
    
    if not request.response or not request.original_query:
        raise HTTPException(
            status_code=400, 
            detail="Reflection requires both 'response' and 'original_query' fields"
        )
    
    try:
        event_generator = agent.reflect(
            response=request.response,
            original_query=request.original_query,
            conversation_history=request.conversation_history or [],
            call_id=request.call_id
        )
        
        return await collect_events_to_json(event_generator)
        
    except Exception as e:
        logger.error(f"Error calling reflection capability: {e}")
        raise HTTPException(status_code=400, detail=f"Failed to call reflection: {str(e)}")

# =============================================================================
# KNOWLEDGE BASE ENDPOINTS
# =============================================================================

@router.get("/{agent_id}/kb")
async def list_agent_knowledge_bases(
    agent_id: str = Path(..., description="The agent ID")
):
    """List agent-attached KBs."""
    agent = get_agent_by_id(agent_id)
    
    kb_names = agent.list_knowledge_bases()
    kbs = []
    
    for kb_name in kb_names:
        try:
            kb = KnowledgeBase.get(kb_name)
            if kb:
                kbs.append({
                    "name": kb.name,
                    "description": kb.description,
                    "document_count": len(getattr(kb, 'documents', [])),
                    "status": "active"
                })
        except Exception as e:
            logger.warning(f"Error getting KB info for '{kb_name}': {e}")
            kbs.append({
                "name": kb_name,
                "description": "Unknown",
                "document_count": 0,
                "status": "error"
            })
    
    return kbs

@router.post("/{agent_id}/kb/{kb_id}/search")
async def search_agent_knowledge_base(
    request: KnowledgeBaseSearchRequest,
    agent_id: str = Path(..., description="The agent ID"),
    kb_id: str = Path(..., description="The knowledge base ID")
):
    """Run search query on specific KB."""
    agent = get_agent_by_id(agent_id)
    
    try:
        kb = KnowledgeBase.get(kb_id)
        if not kb:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{kb_id}' not found")
        
        # Check if agent has access to this KB
        agent_kbs = agent.list_knowledge_bases()
        if kb_id not in agent_kbs:
            raise HTTPException(status_code=403, detail=f"Agent does not have access to knowledge base '{kb_id}'")
        
        # Perform search
        results = await kb.search(
            query=request.query,
            limit=request.limit,
            threshold=request.threshold
        )
        
        return {
            "query": request.query,
            "kb_name": kb.name,
            "results": results,
            "total_results": len(results)
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error searching KB '{kb_id}': {e}")
        raise HTTPException(status_code=500, detail=f"Search failed: {str(e)}") 

@router.get("/{agent_id}/subagents/{subagent_name}/tools")
async def get_subagent_tools(agent_id: str, subagent_name: str) -> List[ToolInfoResponse]:
    """Get tools available to a specific subagent."""
    agent = get_agent_by_id(agent_id)
    if subagent_name not in agent._sub_agents:
        raise HTTPException(status_code=404, detail=f"SubAgent '{subagent_name}' not found")
    
    subagent = agent._sub_agents[subagent_name]
    tools = subagent.tool_manager.list_tools()
    
    return [
        ToolInfoResponse(
            name=tool.name,
            description=tool.description or "",
            parameters=tool.get_tool_definition().get("parameters", {}),
            examples=getattr(tool, 'examples', [])
        )
        for tool in tools
    ]


@router.get("/{agent_id}/config", response_model=AgentConfigResponse)
async def get_agent_config(agent_id: str) -> AgentConfigResponse:
    """Get agent configuration including system prompt, model settings, and capabilities."""
    agent = get_agent_by_id(agent_id)
    
    # Helper function to convert config objects to dict for JSON serialization
    def config_to_dict(config_obj):
        if config_obj is None:
            return None
        if hasattr(config_obj, 'model_dump'):
            return config_obj.model_dump()
        if hasattr(config_obj, 'dict'):
            return config_obj.dict()
        if hasattr(config_obj, '__dict__'):
            return config_obj.__dict__
        # Return None instead of string to match type hints
        return None
    
    return AgentConfigResponse(
        name=agent.name,
        description=agent.description,
        icon=agent.icon,
        llm_config=agent.llm_config,
        system_prompt=agent.system_prompt,
        custom_instructions=agent.config.custom_instructions,
        additional_context=agent.config.additional_context,
        examples=agent.config.examples,
        max_turns=agent.config.max_turns,
        enable_planning=agent.config.enable_planning,
        enable_reasoning=agent.config.enable_reasoning,
        enable_reflection=agent.config.enable_reflection,
        enable_retrieval=agent.config.enable_retrieval,
        max_reflection_attempts=agent.config.max_reflection_attempts,
        planning_config=config_to_dict(agent.config.planning_config),
        reasoning_config=config_to_dict(agent.config.reasoning_config),
        reflection_config=config_to_dict(agent.config.reflection_config),
        retrieval_config=config_to_dict(agent.config.retrieval_config),
        knowledge_bases=agent.config.knowledge_bases,
        tool_count=len(agent.tool_manager.list_tools()),
        sub_agent_count=len(agent._sub_agents)
    )


@router.get("/{agent_id}/subagents/{subagent_name}/config", response_model=SubAgentConfigResponse)
async def get_subagent_config(agent_id: str, subagent_name: str) -> SubAgentConfigResponse:
    """Get subagent configuration including system prompt, model settings, and capabilities."""
    agent = get_agent_by_id(agent_id)
    if subagent_name not in agent._sub_agents:
        raise HTTPException(status_code=404, detail=f"SubAgent '{subagent_name}' not found")
    
    subagent = agent._sub_agents[subagent_name]
    
    # Helper function to convert config objects to dict for JSON serialization
    def config_to_dict(config_obj):
        if config_obj is None:
            return None
        if hasattr(config_obj, 'model_dump'):
            return config_obj.model_dump()
        if hasattr(config_obj, 'dict'):
            return config_obj.dict()
        if hasattr(config_obj, '__dict__'):
            return config_obj.__dict__
        # Return None instead of string to match type hints
        return None
    
    return SubAgentConfigResponse(
        name=subagent.name,
        description=subagent.description,
        icon=subagent.icon,
        llm_config=subagent.llm_config,
        system_prompt=subagent.system_prompt,
        custom_instructions=subagent.config.custom_instructions,
        additional_context=subagent.config.additional_context,
        examples=subagent.config.examples,
        max_turns=subagent.config.max_turns,
        enable_planning=subagent.config.enable_planning,
        enable_reasoning=subagent.config.enable_reasoning,
        enable_reflection=subagent.config.enable_reflection,
        enable_retrieval=subagent.config.enable_retrieval,
        max_reflection_attempts=subagent.config.max_reflection_attempts,
        planning_config=config_to_dict(subagent.config.planning_config),
        reasoning_config=config_to_dict(subagent.config.reasoning_config),
        reflection_config=config_to_dict(subagent.config.reflection_config),
        retrieval_config=config_to_dict(subagent.config.retrieval_config),
        knowledge_bases=subagent.config.knowledge_bases,
        tool_count=len(subagent.tool_manager.list_tools()),
        sub_agent_count=len(subagent._sub_agents)
    ) 