"""
AgentFlow Framework

This module provides the core framework for building AI agents, tools, and workflows.
"""

# Fix bs4.__spec__ issue before any imports that might trigger transformers
try:
    from fix_bs4_spec import fix_bs4_spec

    fix_bs4_spec()
except ImportError:
    # Inline fix if the separate module isn't available
    try:
        import importlib.util

        import bs4

        if not hasattr(bs4, "__spec__") or bs4.__spec__ is None:
            bs4.__spec__ = importlib.util.find_spec("bs4")
    except:
        pass

# from .agents.base_agent import BaseAgent  # Temporarily disabled - using new Agent class
from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent

# Import decorators
from framework.decorators import agent, register_agent, tool

# LLMService imported lazily to avoid circular imports
# Import model classes
from framework.models.core_models import ToolRequest, ToolResponse
from framework.models.enums import ExecutionType
from framework.models.executable import Event, EventType, Executable, ExecutionContext
from framework.services import ServiceRegistry
from framework.tools.tool import Tool
from framework.tools.tool_manager import ToolManager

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
    "ServiceRegistry",
    # Decorators
    "agent",
    "register_agent",
    "tool",
    # Models
    "ToolRequest",
    "ToolResponse",
]
