"""
AgentFlow Framework

This module provides the core framework for building AI agents, tools, and workflows.
"""

from typing import TYPE_CHECKING, Any

from framework.batch import dispatch as _dispatch
from framework.tenant_scope import provisioning as _provisioning

if TYPE_CHECKING:
    from framework.agents.agent import Agent
    from framework.agents.sub_agent import SubAgent
    from framework.decorators import tool
    from framework.decorators.agent import agent
    from framework.decorators.sub_agent import sub_agent
    from framework.execution.executable import Executable
    from framework.execution_contract import ExecutionType
    from framework.models.core_models import ToolRequest, ToolResponse
    from framework.models.executable import Event, EventType, ExecutionContext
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


def _load_tenant_setup() -> _provisioning.TenantSetup:
    from framework.bootstrap.provisioning import (  # noqa: PLC0415  # LAYER-1[registration]: only tenant setup should load the system catalog and its extension providers
        setup,
    )

    return setup


async def _process_async_job(
    job_id: str, *, request_payload: dict[str, Any], tenant_id: str | None, user_id: str | None
) -> None:
    from framework.workers.agent_jobs import (  # noqa: PLC0415  # LAYER-1[worker-dispatch]: enqueue and status reads must not start the agent runtime
        process_async_job,
    )

    await process_async_job(job_id, request_payload=request_payload, tenant_id=tenant_id, user_id=user_id)


_dispatch.process_async_job = _process_async_job
_provisioning.tenant_setup = _load_tenant_setup


def __getattr__(name: str):
    if name == "Agent":
        from framework.agents.agent import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            Agent,
        )

        return Agent
    if name == "SubAgent":
        from framework.agents.sub_agent import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            SubAgent,
        )

        return SubAgent
    if name == "agent":
        from framework.decorators.agent import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            agent,
        )

        return agent
    if name == "sub_agent":
        from framework.decorators.sub_agent import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            sub_agent,
        )

        return sub_agent
    if name == "tool":
        from framework.decorators import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            tool,
        )

        return tool
    if name == "Tool":
        from framework.tools.tool import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            Tool,
        )

        return Tool
    if name == "ToolResultCacheMode":
        from framework.tools.tool import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            ToolResultCacheMode,
        )

        return ToolResultCacheMode
    if name == "ToolManager":
        from framework.tools.tool_manager import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            ToolManager,
        )

        return ToolManager
    if name == "ServiceRegistry":
        from framework.utils.service_registry import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            ServiceRegistry,
        )

        return ServiceRegistry
    if name == "ToolRequest":
        from framework.models.core_models import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            ToolRequest,
        )

        return ToolRequest
    if name == "ToolResponse":
        from framework.models.core_models import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            ToolResponse,
        )

        return ToolResponse
    if name == "ExecutionType":
        from framework.execution_contract import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            ExecutionType,
        )

        return ExecutionType
    if name == "Executable":
        from framework.execution.executable import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            Executable,
        )

        return Executable
    if name == "Event":
        from framework.models.executable import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            Event,
        )

        return Event
    if name == "EventType":
        from framework.models.executable import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            EventType,
        )

        return EventType
    if name == "ExecutionContext":
        from framework.models.executable import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            ExecutionContext,
        )

        return ExecutionContext
    if name == "ToolRuntimeContext":
        from framework.tools.runtime_context import (  # noqa: PLC0415  # LAYER-1[public-export]: keep package imports independent of agent, tool and provider startup
            ToolRuntimeContext,
        )

        return ToolRuntimeContext

    raise AttributeError(f"module 'framework' has no attribute {name!r}")
