"""
Simplified Progress Helper for Tools (Event System Compatible)

Provides a clean API for tools to emit progress updates as proper Events.
"""

import uuid
from typing import Any, Optional, Dict, List
from contextvars import ContextVar

# Simple context variable for current tool execution
_tool_execution_context: ContextVar[Optional[Dict[str, Any]]] = ContextVar('tool_execution_context', default=None)


def set_tool_execution_context(context: Dict[str, Any]) -> None:
    """Set the current tool execution context for progress tracking."""
    _tool_execution_context.set(context)


def clear_tool_execution_context() -> None:
    """Clear the current tool execution context."""
    _tool_execution_context.set(None)


def get_context() -> Dict[str, Any]:
    """Get current tool execution context."""
    context = _tool_execution_context.get()
    if not context:
        raise RuntimeError("get_context() can only be used inside @tool functions")
    return context


def progress(message: str, **kwargs) -> str:
    """
    Simple progress function that returns the message.
    
    This is a simplified version for compatibility with tools that use progress().
    The actual progress will be handled by the Event system in the tool execution.
    """
    return message


def get_tool_manager():
    """Get the ToolManager for the current execution context."""
    context = _tool_execution_context.get()
    if not context:
        raise RuntimeError("get_tool_manager() can only be used inside @tool functions")
    
    tool_executor = context.get("tool_executor")
    if not tool_executor:
        raise RuntimeError("Tool executor not available in execution context")
        
    return tool_executor.tool_manager


def get_llm_service():
    """Get the LLM service for making direct LLM calls from tools."""
    context = _tool_execution_context.get()
    if not context:
        raise RuntimeError("get_llm_service() can only be used inside @tool functions")
    
    try:
        from framework.services import ServiceRegistry
        from framework.llm.llm_service import LLMService
        return ServiceRegistry.get('llm_service', LLMService)
    except (ImportError, ValueError) as e:
        raise RuntimeError(f"LLM service not available: {e}")


def get_agent_config():
    """Get the current agent's configuration."""
    context = _tool_execution_context.get()
    if not context:
        raise RuntimeError("get_agent_config() can only be used inside @tool functions")
    
    return {"llm_config": {"model": "gpt-4o-mini", "temperature": 0.7}}


async def call_tool(tool_name: str, **kwargs) -> Any:
    """Call another tool from within a tool."""
    tool_manager = get_tool_manager()
    tool = tool_manager.get_tool(tool_name)
    if not tool:
        raise ValueError(f"Tool '{tool_name}' not found")
    
    return await tool.execute(**kwargs) 