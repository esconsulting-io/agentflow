"""Minimal ToolKit manifest helpers.

The manifest is generated from AgentFlow's existing ``Tool`` runtime objects
instead of being hand-written. This keeps the prototype aligned with the
current decorator contract while leaving room for a later remote ToolKit
runtime to expose the same shape over HTTP.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from framework.registry import tool_registry
from framework.tools.integration_dependencies import integration_dependencies_to_dicts


@dataclass(slots=True, frozen=True)
class ToolKitTool:
    """Declarative ToolKit metadata for one already-registered AgentFlow tool."""

    name: str
    visible_to_agents: tuple[str, ...] = field(default_factory=tuple)
    artifact_type: str | None = None
    prompt_blocks: tuple[str, ...] = field(default_factory=tuple)
    output_schema: dict[str, Any] | None = None


def build_toolkit_manifest(
    *,
    toolkit_id: str,
    name: str,
    version: str,
    description: str,
    tools: Sequence[ToolKitTool],
    mode: Literal["local"] = "local",
) -> dict[str, Any]:
    """Build a ToolKit manifest from tools registered in ``tool_registry``."""
    if mode != "local":
        raise ValueError("ToolKit manifest mode must be 'local'")
    if not tools:
        raise ValueError("ToolKit manifest must include at least one tool")

    manifest_tools: list[dict[str, Any]] = []

    for entry in tools:
        if not isinstance(entry, ToolKitTool):
            raise TypeError("ToolKit manifest tools must be ToolKitTool instances")
        registered_tool = tool_registry.get_tool(entry.name)
        if registered_tool is None:
            raise ValueError(f"ToolKit {toolkit_id!r} references unregistered tool {entry.name!r}")

        tool_data = registered_tool.to_dict()
        manifest_tools.append(
            {
                "name": registered_tool.name,
                "label": tool_data.get("label"),
                "description": registered_tool.description,
                "input_schema": tool_data.get("parameters") or {},
                "output_schema": entry.output_schema or {},
                "auth_mode": tool_data.get("auth_mode", "current"),
                "visible_to": {"agents": list(entry.visible_to_agents)},
                "artifact_type": entry.artifact_type,
                "prompt_blocks": list(entry.prompt_blocks),
                "tags": list(tool_data.get("tags") or []),
                "group": tool_data.get("group"),
                "integration_dependencies": integration_dependencies_to_dicts(
                    getattr(registered_tool, "integration_dependencies", ())
                ),
            }
        )

    return {
        "id": toolkit_id,
        "name": name,
        "version": version,
        "description": description,
        "mode": mode,
        "tools": manifest_tools,
    }
