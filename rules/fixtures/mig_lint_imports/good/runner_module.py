# path: agentflow_core/migrations/env.py
"""The Alembic runner reads operator settings; no revision imports it, so it is out of MIG-5/imports scope."""

from agentflow_core.config.settings import settings

LOCK_TIMEOUT = settings.AGENTFLOW_MIGRATION_LOCK_TIMEOUT_SECONDS
