"""Reserved agent names shared by configuration and framework domains."""

MAIN_AGENT_NAME = "MainAgent"


def is_main_agent_name(name: object) -> bool:
    """Return whether ``name`` is the reserved default agent name."""
    return name == MAIN_AGENT_NAME


def is_main_agent(agent: object) -> bool:
    """Return whether an agent-like object represents the reserved default agent."""
    return is_main_agent_name(getattr(agent, "name", None))
