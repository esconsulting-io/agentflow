"""
Agent module initialization.

This module bootstraps AgentFactory registrations from decorator metadata.
"""

# Import all agent implementation classes
from agents.emails_agent import EmailsAgent
from agents.general_sub_agent import GeneralSubAgent
from agents.main_agent import MainAgent
from agents.meetings_agent import MeetingsAgent
from agents.records_agent import RecordsAgent
from agents.research_agent import ResearchAgent
from agents.salesforce_agent import SalesforceAgent
from agents.secret_agent import SecretAgent
from agents.tasks_agent import TasksAgent
from framework.agents.agent_factory import AgentFactory

_AGENT_IMPLEMENTATIONS = (
    MainAgent,
    GeneralSubAgent,
    SalesforceAgent,
    MeetingsAgent,
    EmailsAgent,
    RecordsAgent,
    TasksAgent,
    ResearchAgent,
    SecretAgent,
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


register_agent_implementations()


__all__ = [
    "MainAgent",
    "GeneralSubAgent",
    "SalesforceAgent",
    "MeetingsAgent",
    "EmailsAgent",
    "RecordsAgent",
    "TasksAgent",
    "ResearchAgent",
    "SecretAgent",
    "register_agent_implementations",
]
