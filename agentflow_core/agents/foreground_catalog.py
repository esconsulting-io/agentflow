"""Check the selected tool graph before persisting a resumable foreground join."""

from agentflow_core.tools.tool import Tool


def foreground_catalog_is_resumable(agent, selected_tools: list[str]) -> bool:
    """A recovered human principal has installation proxy authority, never a saved bearer."""
    pending = [(agent, selected_tools)]
    visited = set()
    while pending:
        current, selected = pending.pop()
        if current.config.id in visited:
            continue
        visited.add(current.config.id)
        if any(
            isinstance(tool, Tool) and tool.auth == "user"
            for tool in current.tool_manager.get_filtered_tools(selected, format="objects")
        ):
            return False
        pending.extend(
            (child, child.tool_manager.list_tools(format="names"))
            for name, child in current.sub_agents.items()
            if name in selected
        )
    return True
