"""Code-owned agent access shared by catalogs, API admission, and dispatch."""

from framework.agents.agent_factory import AgentFactory
from framework.identity.authorization import principal_can_administer_agent_resources as can_access_admin_agents
from framework.identity.principal import AuthenticatedPrincipal


def agent_is_accessible(agent_name: str, principal: AuthenticatedPrincipal | None) -> bool:
    return not AgentFactory.is_admin_only(agent_name) or can_access_admin_agents(principal)
