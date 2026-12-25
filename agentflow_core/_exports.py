"""
AgentFlow Framework

This module provides the core framework for building AI agents, tools, and workflows.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agentflow_core.agents.agent import Agent
    from agentflow_core.agents.sub_agent import SubAgent
    from agentflow_core.decorators import tool
    from agentflow_core.decorators.agent import agent
    from agentflow_core.decorators.sub_agent import sub_agent
    from agentflow_core.execution.executable import Executable
    from agentflow_core.execution_contract import ExecutionType
    from agentflow_core.models.core_models import ToolRequest, ToolResponse
    from agentflow_core.models.executable import Event, EventType, ExecutionContext
    from agentflow_core.tools.runtime_context import ToolRuntimeContext
    from agentflow_core.tools.tool import Tool, ToolResultCacheMode
    from agentflow_core.tools.tool_manager import ToolManager
    from agentflow_core.utils.service_registry import ServiceRegistry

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
        from agentflow_core.agents.agent import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            Agent,
        )

        return Agent
    if name == "SubAgent":
        from agentflow_core.agents.sub_agent import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            SubAgent,
        )

        return SubAgent
    if name == "agent":
        from agentflow_core.decorators.agent import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            agent,
        )

        return agent
    if name == "sub_agent":
        from agentflow_core.decorators.sub_agent import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            sub_agent,
        )

        return sub_agent
    if name == "tool":
        from agentflow_core.decorators import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            tool,
        )

        return tool
    if name == "Tool":
        from agentflow_core.tools.tool import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            Tool,
        )

        return Tool
    if name == "ToolResultCacheMode":
        from agentflow_core.tools.tool import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            ToolResultCacheMode,
        )

        return ToolResultCacheMode
    if name == "ToolManager":
        from agentflow_core.tools.tool_manager import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            ToolManager,
        )

        return ToolManager
    if name == "ServiceRegistry":
        from agentflow_core.utils.service_registry import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            ServiceRegistry,
        )

        return ServiceRegistry
    if name == "ToolRequest":
        from agentflow_core.models.core_models import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            ToolRequest,
        )

        return ToolRequest
    if name == "ToolResponse":
        from agentflow_core.models.core_models import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            ToolResponse,
        )

        return ToolResponse
    if name == "ExecutionType":
        from agentflow_core.execution_contract import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            ExecutionType,
        )

        return ExecutionType
    if name == "Executable":
        from agentflow_core.execution.executable import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            Executable,
        )

        return Executable
    if name == "Event":
        from agentflow_core.models.executable import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            Event,
        )

        return Event
    if name == "EventType":
        from agentflow_core.models.executable import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            EventType,
        )

        return EventType
    if name == "ExecutionContext":
        from agentflow_core.models.executable import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            ExecutionContext,
        )

        return ExecutionContext
    if name == "ToolRuntimeContext":
        from agentflow_core.tools.runtime_context import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            ToolRuntimeContext,
        )

        return ToolRuntimeContext

    raise AttributeError(f"module 'framework' has no attribute {name!r}")
