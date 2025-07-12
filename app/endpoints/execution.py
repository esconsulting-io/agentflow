"""
Agent Execution Endpoints.

This module contains endpoints for executing agents, tools, and sub-agents:
- POST /run - Execute agents with streaming
- POST /chat - Chat with agents  
- POST /achat - Async chat with agents
- POST /tools/{tool_name}/run - Execute tools directly
- POST /subagents/{sub_name}/run - Execute sub-agents directly
- POST /call_tool/{tool_name} - Call tools directly
- POST /call_subagent/{sub_name} - Call sub-agents directly
"""

from fastapi import APIRouter, HTTPException, Path

from .shared import (
    RunRequest, ChatRequest, ToolCallRequest, SubAgentCallRequest,
    get_agent_by_id, extract_client_ids, build_execution_kwargs, build_capability_overrides,
    create_event_stream_response, collect_events_to_json, logger
)

# Create router
router = APIRouter(prefix="/agent", tags=["agent-execution"])

# =============================================================================
# AGENT EXECUTION
# =============================================================================

@router.post("/{agent_id}/run")
async def run_agent(
    request: RunRequest,
    agent_id: str = Path(..., description="The agent ID")
):
    """Run an agent with the given message and return streaming events."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Extract client IDs
        conversation_id, message_id = extract_client_ids(request)
        
        # Build execution kwargs WITHOUT capability overrides (they need special handling)
        kwargs = build_execution_kwargs(
            request, 
            include_ids=False,  # We handle IDs separately
            include_capabilities=False,  # We handle capabilities separately
            additional_overrides=['max_turns', 'max_reflection_attempts']
        )
        
        # Remove parameters we handle separately to avoid conflicts
        kwargs.pop('stream', None)
        kwargs.pop('verbose', None)
        kwargs.pop('conversation_history', None)
        
        # Extract capability overrides and apply them temporarily
        capability_overrides = build_capability_overrides(request)
        original_config = {}
        
        # Temporarily override agent capabilities
        for capability, value in capability_overrides.items():
            if hasattr(agent.config, capability):
                original_config[capability] = getattr(agent.config, capability)
                setattr(agent.config, capability, value)
        
        try:
            # Execute the agent
            event_generator = agent.run(
                input=request.message,
                stream=request.stream,
                verbose=request.verbose,
                conversation_id=conversation_id,
                message_id=message_id,
                conversation_history=request.conversation_history or [],
                **kwargs
            )
        finally:
            # Restore original configuration
            for capability, original_value in original_config.items():
                setattr(agent.config, capability, original_value)
        
        # Return streaming or collected response
        if request.stream:
            return create_event_stream_response(event_generator)
        else:
            events = await collect_events_to_json(event_generator)
            return {"events": events}
            
    except Exception as e:
        logger.error(f"Error running agent: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/{agent_id}/chat")
async def chat_with_agent(
    request: ChatRequest,
    agent_id: str = Path(..., description="The agent ID")
):
    """Chat with an agent and return streaming events."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Extract client IDs
        conversation_id, message_id = extract_client_ids(request)
        
        # Build execution kwargs WITHOUT capability overrides (they need special handling)
        kwargs = build_execution_kwargs(
            request, 
            include_ids=False,  # We handle IDs separately
            include_capabilities=False,  # We handle capabilities separately
            additional_overrides=['max_turns', 'max_reflection_attempts']
        )
        
        # Remove parameters we handle separately to avoid conflicts
        kwargs.pop('stream', None)
        kwargs.pop('verbose', None)
        kwargs.pop('conversation_history', None)
        
        # Extract capability overrides and apply them temporarily
        capability_overrides = build_capability_overrides(request)
        original_config = {}
        
        # Temporarily override agent capabilities
        for capability, value in capability_overrides.items():
            if hasattr(agent.config, capability):
                original_config[capability] = getattr(agent.config, capability)
                setattr(agent.config, capability, value)
        
        try:
            # Execute the agent
            event_generator = agent.run(
                input=request.message,
                stream=True,
                verbose=True,
                conversation_id=conversation_id,
                message_id=message_id,
                conversation_history=request.conversation_history or [],
                **kwargs
            )
            
            # Return streaming response
            return create_event_stream_response(event_generator)
            
        finally:
            # Restore original configuration
            for capability, original_value in original_config.items():
                setattr(agent.config, capability, original_value)
        
    except Exception as e:
        logger.error(f"Error chatting with agent: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/{agent_id}/achat")
async def async_chat_with_agent(
    request: ChatRequest,
    agent_id: str = Path(..., description="The agent ID")
):
    """Async chat with an agent and return collected events."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Extract client IDs
        conversation_id, message_id = extract_client_ids(request)
        
        # Build execution kwargs WITHOUT capability overrides (they need special handling)
        kwargs = build_execution_kwargs(
            request, 
            include_ids=False,  # We handle IDs separately
            include_capabilities=False,  # We handle capabilities separately
            additional_overrides=['max_turns', 'max_reflection_attempts']
        )
        
        # Remove parameters we handle separately to avoid conflicts
        kwargs.pop('stream', None)
        kwargs.pop('verbose', None)
        kwargs.pop('conversation_history', None)
        
        # Extract capability overrides and apply them temporarily
        capability_overrides = build_capability_overrides(request)
        original_config = {}
        
        # Temporarily override agent capabilities
        for capability, value in capability_overrides.items():
            if hasattr(agent.config, capability):
                original_config[capability] = getattr(agent.config, capability)
                setattr(agent.config, capability, value)
        
        try:
            # Execute the agent
            event_generator = agent.run(
                input=request.message,
                stream=False,
                verbose=False,
                conversation_id=conversation_id,
                message_id=message_id,
                conversation_history=request.conversation_history or [],
                **kwargs
            )
        finally:
            # Restore original configuration
            for capability, original_value in original_config.items():
                setattr(agent.config, capability, original_value)
        
        # Collect and return events
        events = await collect_events_to_json(event_generator)
        return {"events": events}
        
    except Exception as e:
        logger.error(f"Error in async chat: {e}")
        raise HTTPException(status_code=500, detail=str(e))

# =============================================================================
# TOOL EXECUTION
# =============================================================================

@router.post("/{agent_id}/tools/{tool_identifier}/run")
async def run_tool_directly(
    request: ToolCallRequest,
    agent_id: str = Path(..., description="The agent ID"),
    tool_identifier: str = Path(..., description="The tool ID or name")
):
    """Run a tool directly with the given arguments."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Find the tool using either ID or name
        tool = agent.tool_manager.get_tool_by_identifier(tool_identifier)
        
        if not tool:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")
        
        # Extract client IDs
        conversation_id, message_id = extract_client_ids(request)
        
        # Execute the tool using the Executable protocol
        import json
        event_generator = tool.run(
            input=json.dumps(request.arguments),
            conversation_id=conversation_id,
            message_id=message_id
        )
        
        # Collect the result from the events
        result = None
        async for event in event_generator:
            if hasattr(event, 'content') and event.content is not None:
                result = event.content
                break
        
        if result is None:
            result = "Tool execution completed"
        
        return {"result": result}
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error running tool: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/{agent_id}/call_tool/{tool_identifier}")
async def call_tool_directly(
    request: ToolCallRequest,
    agent_id: str = Path(..., description="The agent ID"),
    tool_identifier: str = Path(..., description="The tool ID or name")
):
    """Call a tool directly (alias for run_tool_directly)."""
    return await run_tool_directly(request, agent_id, tool_identifier)

# =============================================================================
# SUB-AGENT EXECUTION
# =============================================================================

@router.post("/{agent_id}/subagents/{subagent_identifier}/run")
async def run_sub_agent_directly(
    request: SubAgentCallRequest,
    agent_id: str = Path(..., description="The agent ID"),
    subagent_identifier: str = Path(..., description="The sub-agent ID or name")
):
    """Run a sub-agent directly with the given message."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Find the sub-agent using either ID or name
        sub_agent = agent.get_sub_agent_by_identifier(subagent_identifier)
        
        if not sub_agent:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_identifier}' not found")
        
        # Extract client IDs
        conversation_id, message_id = extract_client_ids(request)
        
        # Build execution kwargs for sub-agent WITHOUT capability overrides (they need special handling)
        kwargs = build_execution_kwargs(
            request, 
            include_ids=False,  # We handle IDs separately
            include_capabilities=False,  # We handle capabilities separately
            additional_overrides=['max_turns', 'max_reflection_attempts']
        )
        
        # Remove parameters we handle separately to avoid conflicts
        kwargs.pop('stream', None)
        kwargs.pop('verbose', None)
        kwargs.pop('conversation_history', None)
        
        # Add additional context if provided
        if request.additional_context:
            kwargs['additional_context'] = request.additional_context
        
        # Extract capability overrides and apply them temporarily
        capability_overrides = build_capability_overrides(request)
        original_config = {}
        
        # Temporarily override sub-agent capabilities
        for capability, value in capability_overrides.items():
            if hasattr(sub_agent.config, capability):
                original_config[capability] = getattr(sub_agent.config, capability)
                setattr(sub_agent.config, capability, value)
        
        try:
            # Execute the sub-agent
            event_generator = sub_agent.run(
                input=request.message,
                conversation_id=conversation_id,
                message_id=message_id,
                conversation_history=request.conversation_history or [],
                **kwargs
            )
        finally:
            # Restore original configuration
            for capability, original_value in original_config.items():
                setattr(sub_agent.config, capability, original_value)
        
        # Return streaming response
        return create_event_stream_response(event_generator)
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error running sub-agent: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/{agent_id}/call_subagent/{subagent_identifier}")
async def call_sub_agent_directly(
    request: SubAgentCallRequest,
    agent_id: str = Path(..., description="The agent ID"),
    subagent_identifier: str = Path(..., description="The sub-agent ID or name")
):
    """Call a sub-agent directly (alias for run_sub_agent_directly)."""
    return await run_sub_agent_directly(request, agent_id, subagent_identifier) 