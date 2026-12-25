"""Compose bundled agent tool defaults with registered tool definitions for tests."""

from __future__ import annotations

from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.tool import Tool


def code_tools_for_agent(agent_name: str) -> list[Tool]:
    """Return the registered tool definitions bundled as defaults for ``agent_name``."""
    from agentflow_core.bundled.agents.tool_defaults import SYSTEM_AGENT_TOOL_DEFAULTS

    default_names = SYSTEM_AGENT_TOOL_DEFAULTS.get(agent_name, frozenset())
    resolved = (tool_registry.get_tool(name) for name in default_names)
    return [tool for tool in resolved if tool is not None]
