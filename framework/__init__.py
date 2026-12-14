"""
AgentFlow Framework

This module provides the core framework for building AI agents, tools, and workflows.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from framework.agents.agent import Agent
    from framework.agents.sub_agent import SubAgent
    from framework.decorators import tool
    from framework.decorators.agent import agent
    from framework.decorators.sub_agent import sub_agent
    from framework.execution_contract import ExecutionType
    from framework.models.core_models import ToolRequest, ToolResponse
    from framework.models.executable import Event, EventType, Executable, ExecutionContext
    from framework.tools.runtime_context import ToolRuntimeContext
    from framework.tools.tool import Tool, ToolResultCacheMode
    from framework.tools.tool_manager import ToolManager
    from framework.utils.service_registry import ServiceRegistry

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
    "ToolRuntimeContext",
    "ToolResultCacheMode",
]


def __getattr__(name: str):
    if name == "Agent":
        from framework.agents.agent import Agent  # noqa: PLC0415  # LAYER-1: PEP 562 public lazy facade

        return Agent
    if name == "SubAgent":
        from framework.agents.sub_agent import (  # noqa: PLC0415  # LAYER-1: PEP 562 public lazy facade
            SubAgent,
        )

        return SubAgent
    if name == "agent":
        from framework.decorators.agent import agent  # noqa: PLC0415  # LAYER-1: PEP 562 public lazy facade

        return agent
    if name == "sub_agent":
        from framework.decorators.sub_agent import (  # noqa: PLC0415  # LAYER-1: PEP 562 public lazy facade
            sub_agent,
        )

        return sub_agent
    if name == "tool":
        from framework.decorators import tool  # noqa: PLC0415  # LAYER-1: PEP 562 public lazy facade

        return tool
    if name == "Tool":
        from framework.tools.tool import Tool  # noqa: PLC0415  # LAYER-1: PEP 562 public lazy facade

        return Tool
    if name == "ToolResultCacheMode":
        from framework.tools.tool import ToolResultCacheMode  # noqa: PLC0415  # LAYER-1: PEP 562 public lazy facade

        return ToolResultCacheMode
    if name == "ToolManager":
        from framework.tools.tool_manager import (  # noqa: PLC0415  # LAYER-1: PEP 562 public lazy facade
            ToolManager,
        )

        return ToolManager
    if name == "ServiceRegistry":
        from framework.utils.service_registry import ServiceRegistry  # noqa: PLC0415  # LAYER-1: PEP 562 lazy facade

        return ServiceRegistry
    if name == "ToolRequest":
        from framework.models.core_models import (  # noqa: PLC0415  # LAYER-1: PEP 562 public lazy facade
            ToolRequest,
        )

        return ToolRequest
    if name == "ToolResponse":
        from framework.models.core_models import (  # noqa: PLC0415  # LAYER-1: PEP 562 public lazy facade
            ToolResponse,
        )

        return ToolResponse
    if name == "ExecutionType":
        from framework.execution_contract import ExecutionType  # noqa: PLC0415  # LAYER-1: PEP 562 public lazy facade

        return ExecutionType
    if name == "Executable":
        from framework.models.executable import (  # noqa: PLC0415  # LAYER-1: PEP 562 public lazy facade
            Executable,
        )

        return Executable
    if name == "Event":
        from framework.models.executable import Event  # noqa: PLC0415  # LAYER-1: PEP 562 public lazy facade

        return Event
    if name == "EventType":
        from framework.models.executable import (  # noqa: PLC0415  # LAYER-1: PEP 562 public lazy facade
            EventType,
        )

        return EventType
    if name == "ExecutionContext":
        from framework.models.executable import (  # noqa: PLC0415  # LAYER-1: PEP 562 public lazy facade
            ExecutionContext,
        )

        return ExecutionContext
    if name == "ToolRuntimeContext":
        from framework.tools.runtime_context import (  # noqa: PLC0415  # LAYER-1: PEP 562 public lazy facade
            ToolRuntimeContext,
        )

        return ToolRuntimeContext

    raise AttributeError(f"module 'framework' has no attribute {name!r}")
