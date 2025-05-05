# Framework package initialization

from .base_agent import BaseAgent
from .base_tool import BaseTool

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

# Define what gets imported with `from framework import *`
# (though explicit imports are generally preferred)
__all__ = [
    "BaseAgent",
    "BaseTool",
    "tool",
    "agent",
    "register_agent",
    "LLMService",
    "OpenAICompletionService",
    "agent_registry",  # Export registry dict
    "deferred_registrations",  # Export deferred list
    "finalize_tool_registrations",  # Export finalize function
]

# REMOVE DEFINITIONS that were moved to registry.py
# agent_registry: Dict[str, BaseAgent] = {}
# deferred_registrations: List[Dict[str, Any]] = []
# def finalize_tool_registrations():
#    ...
