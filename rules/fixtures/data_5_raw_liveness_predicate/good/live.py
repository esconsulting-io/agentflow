# path: agentflow_core/services/example.py
import sqlalchemy as sa

from agentflow_core.database.migration_models import LLMConfigurationModel, SlackBot


def live_configs():
    return sa.select(LLMConfigurationModel).where(LLMConfigurationModel.live())


def soft_delete(config):
    config.deleted_at = sa.func.now()  # an instance write, not a predicate
    return config.deleted_at is None


def active_bots():
    return sa.select(SlackBot).where(SlackBot.is_active)  # not a paired-flag entity
