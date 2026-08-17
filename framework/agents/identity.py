"""Canonical identities for reserved framework agents."""

from config.settings import MAIN_AGENT_NAME


def is_main_agent_name(name: object) -> bool:
    """Return whether ``name`` is the reserved tenant root-agent name."""
    return name == MAIN_AGENT_NAME


def is_main_agent(agent: object) -> bool:
    """Return whether an agent-like object represents the tenant root agent."""
    return is_main_agent_name(getattr(agent, "name", None))
