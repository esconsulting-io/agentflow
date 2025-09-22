"""
AgentFlow Framework

This module provides the core framework for building AI agents, tools, and workflows.
"""

# from .agents.base_agent import BaseAgent  # Temporarily disabled - using new Agent class
from .agents.agent import Agent
from .agents.sub_agent import SubAgent

# Import decorators
from .decorators import agent, register_agent, tool
from .llm.llm_service import LLMService

# Import model classes
from .models.core_models import ToolRequest, ToolResponse
from .models.enums import ExecutionType
from .models.executable import Event, EventType, Executable, ExecutionContext
from .services import ServiceRegistry
from .tools.tool import Tool
from .tools.tool_manager import ToolManager

# Define what gets imported with `from framework import *`
__all__ = [
    # Core classes
    "Executable",
    "Event",
    "EventType",
    "ExecutionContext",
    "ExecutionType",
    # Agent classes
    "Agent",
    "SubAgent",
    # 'BaseAgent',  # Temporarily disabled - using new Agent class
    # Tool classes
    "Tool",
    # 'BaseTool',  # Temporarily disabled - using new Tool class
    "ToolManager",
    # Services
    "LLMService",
    "ServiceRegistry",
    # Decorators
    "agent",
    "register_agent",
    "tool",
    # Models
    "ToolRequest",
    "ToolResponse",
]
