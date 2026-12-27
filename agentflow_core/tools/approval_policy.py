"""A tool's workspace approval default, and the rule that only an agent-resource admin waives it for an agent."""

from __future__ import annotations

from typing import Any, Literal

from agentflow_core.approval_config import ApprovalConfig, validate_approval_timeout_seconds
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.tool_service import ToolCatalogRow


def stored_workspace_approval(
    configuration: dict[str, Any], *, tool_name: str
) -> ApprovalConfig | None | Literal["unset"]:
    """The workspace approval default stored on the tool row, or ``"unset"`` when the row stores none."""
    if "require_approval" not in configuration:
        return "unset"
    require_approval = configuration["require_approval"]
    if not isinstance(require_approval, bool):
        raise RuntimeError(f"tools.configuration.require_approval for tool '{tool_name}' must be a boolean")
    if not require_approval:
        return None
    timeout = validate_approval_timeout_seconds(
        configuration.get("approval_timeout"),
        field_name=f"tools.configuration.approval_timeout for tool '{tool_name}'",
    )
    return ApprovalConfig(enabled=True, timeout_seconds=timeout)


def workspace_approval(row: ToolCatalogRow) -> ApprovalConfig | None:
    """The approval every run of the tool gets unless an agent overrides it: the stored default, else the tool's
    registered default."""
    stored = stored_workspace_approval(row.configuration, tool_name=row.name)
    if stored != "unset":
        return stored
    runtime = tool_registry.get_tool(row.name)
    if runtime is None:
        return ApprovalConfig(enabled=True) if row.default_requires_approval else None
    approval = getattr(runtime, "approval_config", None)
    return approval if isinstance(approval, ApprovalConfig) and approval.enabled else None
