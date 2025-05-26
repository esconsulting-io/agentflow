# Framework package initialization

from .base_agent import BaseAgent
from .base_tool import BaseTool

from .tool_manager import ToolManager

# Import decorators
from .decorators import agent, register_agent, tool

# Import LLM service classes/protocols
from .llm_service import LLMService, OpenAICompletionService

# Import registry functions/vars if they need to be accessible via `framework.`
from .registry import (
    agent_registry,
    deferred_registrations,
    finalize_tool_registrations,
)

from .call_tracker import CallTracker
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
    "deferred_registrations",
    "finalize_tool_registrations",
    "CallTracker",
    "ServiceRegistry",
]