"""Code-owned agent access shared by catalogs, API admission, and dispatch."""

from collections.abc import Mapping, Sequence
from typing import TypeVar

from agentflow_core.agent_catalog.definitions import agent_definitions
from agentflow_core.database.base import AgentRef
from agentflow_core.identity.authorization import (
    principal_can_administer_agent_resources as can_access_admin_agents,
    principal_can_author_agent_resources,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.models.agent_models import AgentAccess


def can_access_agent(access: AgentAccess, principal: AuthenticatedPrincipal | None) -> bool:
    """Whether ``principal`` may list and run an agent declared with ``access``."""
    match access:
        case "everyone":
            return True
        case "agent_authors":
            return principal_can_author_agent_resources(principal)
        case "admins":
            return can_access_admin_agents(principal)


def agent_is_accessible(agent_name: str, principal: AuthenticatedPrincipal | None) -> bool:
    return can_access_agent(agent_definitions.get().agent_access(agent_name), principal)


_Assigned = TypeVar("_Assigned", str, AgentRef)


def visible_agent_associations(
    associations: Mapping[str, Sequence[_Assigned]], *, principal: AuthenticatedPrincipal | None
) -> dict[str, list[_Assigned]]:
    """Drop the agents ``principal`` may not see from each resource's agent names or refs."""

    def name_of(agent: _Assigned) -> str:
        return agent if isinstance(agent, str) else agent.name

    names = {name_of(agent) for assigned in associations.values() for agent in assigned}
    visible = {name for name in names if agent_is_accessible(name, principal)}
    return {
        resource_id: [agent for agent in assigned if name_of(agent) in visible]
        for resource_id, assigned in associations.items()
    }
