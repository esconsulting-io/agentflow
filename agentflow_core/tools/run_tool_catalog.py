"""Ephemeral Standard tools derived from a run's resources and active workflow."""

from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.models.tool_data import ToolData
from agentflow_core.tool_catalog import RUN_RESOURCE_TOOL_LABELS
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.tool_service import ToolService


def run_tool_names(context: RuntimeContext | None) -> set[str]:
    if context is None:
        return set()
    labels = set()
    if context.goal_mode_active:
        labels.add("Active goal")
    if context.knowledge_bases:
        labels.add("Run knowledge bases")
    if context.skills:
        labels.add("Run skills")
    if context.artifacts:
        labels.add("Run artifacts")
    return {name for name, reasons in RUN_RESOURCE_TOOL_LABELS.items() if labels.intersection(reasons)}


async def load_run_tool_catalog() -> dict[str, ToolData]:
    """One read, no persisted grants and no external provisioning."""
    return {
        tool.name: tool
        for tool in await ToolService.list_tools_by_names(sorted(RUN_RESOURCE_TOOL_LABELS))
        if tool.source == "system" and tool_registry.get_tool(tool.name) is not None
    }
