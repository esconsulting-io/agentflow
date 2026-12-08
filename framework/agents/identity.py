"""Canonical identities for reserved framework agents."""

MAIN_AGENT_NAME = "MainAgent"
AGENTFLOW_DESIGNER_NAME = "AgentflowDesigner"
AGENTFLOW_DESIGNER_ID = "35e3fbd6-e145-46f2-b091-8db7e53b4ea2"


def is_main_agent_name(name: object) -> bool:
    """Return whether ``name`` is the reserved default agent name."""
    return name == MAIN_AGENT_NAME


def is_main_agent(agent: object) -> bool:
    """Return whether an agent-like object represents the reserved default agent."""
    return is_main_agent_name(getattr(agent, "name", None))


def is_agent_deletion_protected(agent: object) -> bool:
    """Bundled agents and the reserved default agent cannot be deleted."""
    return is_main_agent(agent) or bool(getattr(agent, "is_system_agent", False))
