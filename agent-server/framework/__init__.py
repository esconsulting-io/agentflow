# Framework package initialization

from .agents.base_agent import BaseAgent
from .tools.base_tool import BaseTool

from .tools.tool_manager import ToolManager

# Import decorators
from .tools.decorators import agent, register_agent, tool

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
    "LLMService",
    "OpenAICompletionService",
    "agent_registry",
    "deferred_agent_registrations",
    "deferred_tool_registrations",
    "CallTracker",
    "ServiceRegistry",
]