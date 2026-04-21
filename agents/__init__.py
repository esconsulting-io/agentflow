"""
Agent module initialization.

This module bootstraps AgentFactory registrations from decorator metadata.

Placeholder — MainAgent self-spawn:
    A generic "SubAgent" class previously existed here to let MainAgent delegate
    work to an autonomous worker. That was the wrong shape. The planned
    replacement is a ``spawn_task(task, parallel=True)`` tool on MainAgent that
    instantiates a fresh MainAgent (inheriting its full tool + sub-agent set) in
    an empty conversation, running inline or dispatched through
    ``framework/batch/`` + ``tools/internal/background_sub_agents.py``. No
    separate agent class needed.
"""

# Import all agent implementation classes
from agents.emails_agent import EmailsAgent
from agents.jedi_agent import JediAgent
from agents.main_agent import MainAgent
from agents.meetings_agent import MeetingsAgent
from agents.records_agent import RecordsAgent
from agents.research_agent import ResearchAgent
from agents.secret_agent import SecretAgent
from agents.tasks_agent import TasksAgent
from framework.agents.agent_factory import AgentFactory

_AGENT_IMPLEMENTATIONS = (
    MainAgent,
    MeetingsAgent,
    EmailsAgent,
    RecordsAgent,
    TasksAgent,
    ResearchAgent,
    SecretAgent,
    JediAgent,
)


def _decorated_agent_name(agent_class: type) -> str:
    config = getattr(agent_class, "_agent_config", None)
    agent_name = getattr(config, "name", None)
    if not isinstance(agent_name, str) or not agent_name:
        raise ValueError(f"Agent class {agent_class.__name__} is missing decorator configuration")
    return agent_name


def register_agent_implementations() -> None:
    """
    Register all agent implementations with the factory from decorator config.
    """
    for agent_class in _AGENT_IMPLEMENTATIONS:
        AgentFactory.register_implementation(
            _decorated_agent_name(agent_class),
            agent_class,
        )


__all__ = [
    "MainAgent",
    "MeetingsAgent",
    "EmailsAgent",
    "RecordsAgent",
    "TasksAgent",
    "ResearchAgent",
    "SecretAgent",
    "register_agent_implementations",
]
