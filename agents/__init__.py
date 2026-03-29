"""
Agent module initialization.

This module provides explicit registration of agent implementations with the AgentFactory.
This replaces the old decorator-based registration system.

All agent implementations must be registered here during application startup.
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


def register_agent_implementations() -> None:
    """
    Register all agent implementations with the factory.

    This replaces the decorator-based registration (@agent, @sub_agent).
    MUST be called during application startup before any agents are created.

    Agent names registered here must match the 'name' column in the agents table.
    """
    # Register main agent
    AgentFactory.register_implementation("MainAgent", MainAgent)

    # Register sub-agents
    AgentFactory.register_implementation("SubAgent", GeneralSubAgent)  # GeneralSubAgent is stored as SubAgent in DB
    AgentFactory.register_implementation("SalesforceAgent", SalesforceAgent)
    AgentFactory.register_implementation("MeetingsAgent", MeetingsAgent)
    AgentFactory.register_implementation("EmailsAgent", EmailsAgent)
    AgentFactory.register_implementation("RecordsAgent", RecordsAgent)
    AgentFactory.register_implementation("TasksAgent", TasksAgent)
    AgentFactory.register_implementation("ResearchAgent", ResearchAgent)
    AgentFactory.register_implementation("WordOfTheDayAgent", SecretAgent)  # SecretAgent is stored as WordOfTheDayAgent in DB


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
