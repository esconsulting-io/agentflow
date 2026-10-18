"""Code-owned agent access shared by catalogs, API admission, and dispatch."""

from typing import Any

from config.settings import settings
from framework.agents.agent_factory import AgentFactory


def can_access_admin_agents(principal: Any) -> bool:
    """Customer runtime credentials cannot acquire control-plane agent access."""
    if principal is None or getattr(principal, "principal_type", None) not in {"user", "machine"}:
        return False
    if getattr(principal, "token_use", None) == "runtime_session":
        return False
    identity = getattr(principal, "identity", None)
    if settings.DEV_AUTH_BYPASS and getattr(identity, "subject", None) == "dev|local-dev-user":
        return True
    return bool({"agentflow:admin", "agentflow:admin:*", "agentflow:*"} & set(getattr(principal, "token_scopes", ())))


def agent_is_accessible(agent_name: str, principal: Any) -> bool:
    return not AgentFactory.is_admin_only(agent_name) or can_access_admin_agents(principal)
