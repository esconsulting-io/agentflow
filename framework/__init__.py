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
    except (ImportError, AttributeError):
        pass


__all__ = [
    "Agent",
    "SubAgent",
    "agent",
    "sub_agent",
    "tool",
    "Tool",
    "ToolManager",
    "ServiceRegistry",
    "ToolRequest",
    "ToolResponse",
    "ExecutionType",
    "Executable",
    "Event",
    "EventType",
    "ExecutionContext",
]


def __getattr__(name: str):
    if name == "Agent":
        from framework.agents.agent import Agent

        return Agent
    if name == "SubAgent":
        from framework.agents.sub_agent import SubAgent

        return SubAgent
    if name == "agent":
        from framework.decorators.agent import agent

        return agent
    if name == "sub_agent":
        from framework.decorators.sub_agent import sub_agent

        return sub_agent
    if name == "tool":
        from framework.decorators import tool

        return tool
    if name == "Tool":
        from framework.tools.tool import Tool

        return Tool
    if name == "ToolManager":
        from framework.tools.tool_manager import ToolManager

        return ToolManager
    if name == "ServiceRegistry":
        from framework.services import ServiceRegistry

        return ServiceRegistry
    if name == "ToolRequest":
        from framework.models.core_models import ToolRequest

        return ToolRequest
    if name == "ToolResponse":
        from framework.models.core_models import ToolResponse

        return ToolResponse
    if name == "ExecutionType":
        from framework.models.enums import ExecutionType

        return ExecutionType
    if name == "Executable":
        from framework.models.executable import Executable

        return Executable
    if name == "Event":
        from framework.models.executable import Event

        return Event
    if name == "EventType":
        from framework.models.executable import EventType

        return EventType
    if name == "ExecutionContext":
        from framework.models.executable import ExecutionContext

        return ExecutionContext

    raise AttributeError(f"module 'framework' has no attribute {name!r}")
