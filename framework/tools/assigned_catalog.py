"""Resolve assigned tools and policies without constructing an agent graph."""

from framework.database.connection import get_current_tenant
from framework.integrations.availability import filter_required_integration_tools
from framework.registry import tool_registry
from framework.services.tool_service import ToolData, ToolService, tool_runtime_from_data
from framework.tools.tool import Tool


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
    for tool_name in tool_names:
        tool = registered_tools[tool_name]
        if tool is None:
            persisted_tool = persisted_tools.get(tool_name)
            tool = tool_runtime_from_data(persisted_tool) if persisted_tool is not None else None
        if tool is None:
            raise ValueError(f"Active assignment for tool '{tool_name}' on agent '{agent_name}' has no catalog tool")
        tools.append(tool)
    available = await filter_required_integration_tools(tools, tenant_id=get_current_tenant())
    return tools, available
