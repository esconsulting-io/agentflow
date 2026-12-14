"""Resolve assigned tools and policies without constructing an agent graph."""

from framework.database.connection import get_current_tenant
from framework.integrations.availability import filter_required_integration_tools
from framework.models.tool_data import ToolData
from framework.observability.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.tools.registry import tool_registry
from framework.tools.tool import Tool
from framework.tools.tool_service import ToolService, tool_runtime_from_data

logger = get_logger()


async def resolve_assigned_tools(
    agent_name: str, tool_names: list[str], *, persisted_tools: dict[str, ToolData] | None = None
) -> tuple[list[Tool], list[Tool]]:
    registered_tools = {name: tool_registry.get_tool(name) for name in tool_names}
    missing_names = [name for name in tool_names if registered_tools[name] is None]
    persisted_tools = (
        persisted_tools
        if persisted_tools is not None
        else {tool.name: tool for tool in await ToolService.list_tools_by_names(missing_names)}
    )
    tools = []
    observations = []
    for tool_name in tool_names:
        tool = registered_tools[tool_name]
        if tool is None:
            persisted_tool = persisted_tools.get(tool_name)
            if persisted_tool is None:
                raise ValueError(
                    f"Active assignment for tool '{tool_name}' on agent '{agent_name}' has no catalog tool"
                )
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
