"""Resolve assigned tools and policies without constructing an agent graph."""

from agentflow_core.database.connection import get_current_tenant
from agentflow_core.integrations.availability import filter_required_integration_tools
from agentflow_core.models.tool_data import ToolData
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.tool import Tool
from agentflow_core.tools.tool_service import ToolService, tool_runtime_from_data

logger = get_logger()


async def resolve_assigned_tools(
    agent_name: str, tool_names: list[str], *, persisted_tools: dict[str, ToolData] | None = None
) -> tuple[list[Tool], list[Tool]]:
    persisted_tools = (
        persisted_tools
        if persisted_tools is not None
        else {tool.name: tool for tool in await ToolService.list_tools_by_names(tool_names)}
    )
    tools = []
    observations = []
    for tool_name in tool_names:
        persisted_tool = persisted_tools.get(tool_name)
        if persisted_tool is None:
            raise ValueError(f"Active assignment for tool '{tool_name}' on agent '{agent_name}' has no catalog tool")
        definition = tool_registry.get_tool(tool_name)
        if definition is not None:
            tool = definition.with_catalog_id(persisted_tool.id)
        else:
            try:
                tool = tool_runtime_from_data(persisted_tool)
            except (ValueError, TypeError, RuntimeError) as exc:
                # One stored tool that no longer loads (the tools API reports it as tool_unloadable) is left out
                # of the agent; it never stops the agent's other tools from loading.
                tenant = get_current_tenant()
                logger.error(
                    f"Excluded tool '{tool_name}' from agent '{agent_name}' in tenant '{tenant}': it cannot be "
                    f"loaded: {redact_text(str(exc), max_chars=500)}",
                    event="tool.unloadable_excluded",
                    data={"tool_name": tool_name, "agent_name": agent_name, "tenant": tenant},
                )
                observations.append((persisted_tool, True))
                continue
            observations.append((persisted_tool, False))
        tools.append(tool)
    await ToolService.record_runtime_load_results(observations)
    available = await filter_required_integration_tools(tools, tenant_id=get_current_tenant())
    return tools, available
