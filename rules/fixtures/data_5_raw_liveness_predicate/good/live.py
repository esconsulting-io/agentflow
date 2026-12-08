# path: framework/services/example.py
import sqlalchemy as sa

from framework.database.migration_models import Agent, LLMConfigurationModel


def live_configs():
    return sa.select(LLMConfigurationModel).where(LLMConfigurationModel.live())


def soft_delete(config):
    config.deleted_at = sa.func.now()  # an instance write, not a predicate
    return config.deleted_at is None


def active_agents():
    return sa.select(Agent).where(Agent.is_active)  # not a paired-flag entity
