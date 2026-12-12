"""Code-owned agent access shared by catalogs, API admission, and dispatch."""

from framework.agents.agent_factory import AgentFactory
from framework.identity.authorization import (
    principal_can_administer_agent_resources as can_access_admin_agents,
    principal_can_author_agent_resources,
)
from framework.identity.principal import AuthenticatedPrincipal
from framework.models.agent_models import AgentAccess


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
    return can_access_agent(AgentFactory.agent_access(agent_name), principal)
