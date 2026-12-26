"""A tool's workspace approval default, and the rule that only an agent-resource admin waives it for an agent."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.approval_config import ApprovalConfig, validate_approval_timeout_seconds
from agentflow_core.identity.authorization import principal_can_administer_agent_resources
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.tool_service import ToolCatalogRow, ToolService


class ApprovalWaiverDenied(PermissionError):
    """A non-admin tried to turn off approval that the workspace requires for a tool."""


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


async def require_approval_overrides_within_policy(
    session: AsyncSession,
    principal: AuthenticatedPrincipal,
    require_approval: Mapping[str, bool | None],
    *,
    sub_agents: bool = False,
) -> None:
    """Refuse a non-admin's agent override that turns off approval the workspace requires; tightening is allowed.

    ``require_approval`` maps tool ids to the agent's ``require_approval`` override (None: no override).
    """
    if principal_can_administer_agent_resources(principal):
        return
    waived = [tool_id for tool_id, required in require_approval.items() if required is False]
    if not waived:
        return
    if sub_agents:
        from sqlalchemy import select

        from agentflow_core.agents.agent_factory import AgentFactory
        from agentflow_core.agents.sub_agent import SubAgent
        from agentflow_core.database.migration_models import Agent

        names = await session.scalars(select(Agent.name).where(Agent.id.in_(waived), Agent.is_system_agent.is_(True)))
        AgentFactory.ensure_implementations_registered()
        implementations = AgentFactory.list_implementations()
        required = []
        for name in names:
            implementation = implementations[name]
            if not issubclass(implementation, SubAgent):
                raise ValueError(f"{name} is not a sub-agent")
            default = implementation._sub_agent_definition.approval_config
            if default is not None and default.enabled:
                required.append(name)
    else:
        rows = await ToolService.list_catalog_metadata(include_unavailable=True, session=session, tool_ids=waived)
        required = [row.name for row in rows if workspace_approval(row) is not None]
    if required:
        raise ApprovalWaiverDenied(
            f"Only a tenant admin can turn off approval the workspace requires for: {', '.join(sorted(required))}."
        )
