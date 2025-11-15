"""
Agent module initialization.

This module provides explicit registration of agent implementations with the AgentFactory.
This replaces the old decorator-based registration system.

All agent implementations must be registered here during application startup.
"""

# Import all agent implementation classes
from agents.emails_agent import EmailsAgent
from agents.master_agent import MasterAgent
from agents.meetings_agent import MeetingsAgent
from agents.salesforce_agent import SalesforceAgent
from agents.secret_agent import SecretAgent
from agents.tasks_agent import TasksAgent
from framework.agents.agent_factory import AgentFactory


def register_agent_implementations() -> None:
    """
    Register all agent implementations with the factory.

    This replaces the decorator-based registration (@agent, @sub_agent).
    MUST be called during application startup before any agents are created.

    The agent types registered here must match the agent_type values
    in the database (set by migration 003_new_agent_architecture).

    Mappings:
        - 'master' -> MasterAgent (MainAgent in database)
        - 'salesforce' -> SalesforceAgent
        - 'meetings' -> MeetingsAgent
        - 'emails' -> EmailsAgent
        - 'tasks' -> TasksAgent
        - 'secret' -> SecretAgent (WordOfTheDayAgent in database)
    """
    # Register master agent
    AgentFactory.register_implementation("master", MasterAgent)

    # Register sub-agents
    AgentFactory.register_implementation("salesforce", SalesforceAgent)
    AgentFactory.register_implementation("meetings", MeetingsAgent)
    AgentFactory.register_implementation("emails", EmailsAgent)
    AgentFactory.register_implementation("tasks", TasksAgent)
    AgentFactory.register_implementation("secret", SecretAgent)


# Auto-register when module is imported
# This ensures agents are registered before they're needed
register_agent_implementations()


__all__ = [
    "MasterAgent",
    "SalesforceAgent",
    "MeetingsAgent",
    "EmailsAgent",
    "TasksAgent",
    "SecretAgent",
    "register_agent_implementations",
]
