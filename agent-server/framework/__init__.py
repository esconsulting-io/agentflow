# Framework package initialization

from .agents.base_agent import BaseAgent
from .tools.base_tool import BaseTool

from .tools.tool_manager import ToolManager

# Import decorators
from .tools.decorators import agent, register_agent, tool

# Import progress helper, tool composition, and context access
from .streaming.progress import (
    progress, 
    call_tool, 
    get_context, 
    get_tool_manager, 
    get_llm_service, 
    get_agent_config
)

# Import stream progress decorator and utilities
from .streaming.stream_progress import (
    stream_progress,
    send_progress,
    stream_context
)

# Import LLM service classes/protocols
from .llm.llm_service import LLMService, OpenAICompletionService

# Import registry functions/vars if they need to be accessible via `framework.`
from .registry import (
    agent_registry,
    deferred_agent_registrations,
    deferred_tool_registrations,
)

from .streaming.call_tracker import CallTracker
from .services import ServiceRegistry

# Define what gets imported with `from framework import *`
__all__ = [
    "BaseAgent",
    "BaseTool",
    "ToolManager",
    "tool",
    "agent",
    "register_agent",
    "progress",
    "call_tool",
    "get_context",
    "get_tool_manager", 
    "get_llm_service",
    "get_agent_config",
    "stream_progress",
    "send_progress",
    "stream_context",
    "LLMService",
    "OpenAICompletionService",
    "agent_registry",
    "deferred_agent_registrations",
    "deferred_tool_registrations",
    "CallTracker",
    "ServiceRegistry",
]