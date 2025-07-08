"""
Tool utilities for consistent tool call building and management.

This module provides utilities to eliminate duplication in tool call building
and ensure consistent OpenAI tool call structure across the codebase.
"""

import uuid
import json
from typing import Dict, Any, Optional

from .serialization import json_serialize_fallback


def build_tool_call(
    tool_name: str, 
    arguments: Dict[str, Any], 
    call_id: Optional[str] = None
) -> Dict[str, Any]:
    """
    Build a standard OpenAI tool call structure.
    
    This utility eliminates duplication across the codebase where tool calls
    are built in multiple places with the same pattern.
    
    Args:
        tool_name: Name of the tool to call
        arguments: Dictionary of arguments to pass to the tool
        call_id: Optional custom call ID (generates one if not provided)
        
    Returns:
        Standard OpenAI tool call dictionary structure
        
    Example:
        >>> build_tool_call("planning", {"query": "What is AI?", "agent_name": "MasterAgent"})
        {
            "id": "planning_a1b2c3d4",
            "type": "function",
            "function": {
                "name": "planning",
                "arguments": '{"query": "What is AI?", "agent_name": "MasterAgent"}'
            }
        }
    """
    return {
        "id": call_id or f"{tool_name}_{uuid.uuid4().hex[:8]}",
        "type": "function",
        "function": {
            "name": tool_name,
            "arguments": json.dumps(arguments, default=json_serialize_fallback)
        }
    }


def build_capability_tool_call(
    capability_name: str,
    query: str,
    conversation_history: list,
    agent_name: str,
    call_id: Optional[str] = None,
    **additional_args
) -> Dict[str, Any]:
    """
    Build a tool call for capability tools (planning, reasoning, reflection, retrieval).
    
    This is a convenience function for the common pattern of calling capability tools
    with standard arguments.
    
    Args:
        capability_name: Name of the capability tool ("planning", "reasoning", etc.)
        query: The user query or text to process
        conversation_history: Recent conversation history (typically last 10 messages)
        agent_name: Name of the agent making the call
        call_id: Optional custom call ID
        **additional_args: Additional capability-specific arguments
        
    Returns:
        Standard OpenAI tool call dictionary structure
    """
    # Build standard capability arguments
    arguments = {
        "query": query,
        "conversation_history": conversation_history,
        "agent_name": agent_name,
        **additional_args
    }
    
    return build_tool_call(capability_name, arguments, call_id)


def build_reflection_tool_call(
    response: str,
    original_query: str,
    conversation_history: list,
    agent_name: str,
    call_id: Optional[str] = None
) -> Dict[str, Any]:
    """
    Build a tool call specifically for reflection capability.
    
    Reflection has different arguments than other capabilities, so this
    provides a specialized builder.
    
    Args:
        response: The response to reflect on
        original_query: The original user query
        conversation_history: Recent conversation history
        agent_name: Name of the agent making the call
        call_id: Optional custom call ID
        
    Returns:
        Standard OpenAI tool call dictionary structure
    """
    arguments = {
        "response": response,
        "original_query": original_query,
        "conversation_history": conversation_history,
        "agent_name": agent_name
    }
    
    return build_tool_call("reflection", arguments, call_id) 


async def execute_capability_tool(
    agent,
    capability_name: str,
    query: str,
    conversation_history: list,
    agent_name: str,
    context,
    **additional_args
):
    """
    Execute a capability tool with unified tool call handling.
    
    This helper function encapsulates the common pattern of:
    1. Building the capability tool call
    2. Adding it to conversation history via _handle_tool_calls
    3. Executing the tool
    
    Args:
        agent: The agent instance (needed for _handle_tool_calls and _execute_tool_calls)
        capability_name: Name of the capability tool
        query: The user query or text to process
        conversation_history: Recent conversation history
        agent_name: Name of the agent making the call
        context: Execution context
        **additional_args: Additional capability-specific arguments
        
    Yields:
        Events from tool execution
    """
    # Build the capability tool call
    tool_call = build_capability_tool_call(
        capability_name=capability_name,
        query=query,
        conversation_history=conversation_history,
        agent_name=agent_name,
        **additional_args
    )
    
    # Use unified tool call handling
    await agent._handle_tool_calls([tool_call], context)
    
    # Execute the tool
    async for event in agent._execute_tool_calls([tool_call], context):
        yield event


async def execute_reflection_tool(
    agent,
    response: str,
    original_query: str,
    conversation_history: list,
    agent_name: str,
    context
):
    """
    Execute a reflection tool with unified tool call handling.
    
    This helper function encapsulates the common pattern for reflection specifically.
    
    Args:
        agent: The agent instance
        response: The response to reflect on
        original_query: The original user query
        conversation_history: Recent conversation history
        agent_name: Name of the agent making the call
        context: Execution context
        
    Yields:
        Events from reflection tool execution
    """
    # Build the reflection tool call
    tool_call = build_reflection_tool_call(
        response=response,
        original_query=original_query,
        conversation_history=conversation_history,
        agent_name=agent_name
    )
    
    # Use unified tool call handling
    await agent._handle_tool_calls([tool_call], context)
    
    # Execute the tool
    async for event in agent._execute_tool_calls([tool_call], context):
        yield event 