"""Enforce the workspace approval policy for tool and sub-agent assignments."""

from collections.abc import Mapping

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.agents.sub_agent import SubAgent
from agentflow_core.database.migration_models import Agent
from agentflow_core.identity.authorization import principal_can_administer_agent_resources
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.tools.approval_policy import workspace_approval
from agentflow_core.tools.tool_service import ToolService


class ApprovalWaiverDenied(PermissionError):
    """A non-admin tried to turn off approval that the workspace requires for a tool."""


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
