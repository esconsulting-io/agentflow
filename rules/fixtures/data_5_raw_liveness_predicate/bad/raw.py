# path: agentflow_core/services/example.py
import sqlalchemy as sa

from agentflow_core.database.migration_models import Agent, LLMConfigurationModel, SlackInstallation


def live_configs():
    return sa.select(LLMConfigurationModel).where(
        LLMConfigurationModel.is_active,  # expect: DATA-5/raw-liveness-predicate
        LLMConfigurationModel.deleted_at.is_(None),  # expect: DATA-5/raw-liveness-predicate
    )


def enabled_installations():
    return sa.select(SlackInstallation).where(SlackInstallation.is_enabled)  # expect: DATA-5/raw-liveness-predicate


def live_agents():
    return sa.select(Agent).where(Agent.is_active)  # expect: DATA-5/raw-liveness-predicate
