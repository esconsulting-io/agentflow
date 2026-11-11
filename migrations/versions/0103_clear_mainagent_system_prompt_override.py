"""Clear legacy MainAgent system_prompt overrides.

Revision ID: 0103_clear_mainagent_system_prompt_override
Revises: 0102_scheduled_jobs_unique_type
Create Date: 2026-06-18
"""

import logging

from alembic import op

revision = "0103_clear_mainagent_system_prompt_override"
down_revision = "0102_scheduled_jobs_unique_type"
branch_labels = None
depends_on = None
backward_compatible = False
logger = logging.getLogger("alembic.runtime.migration")


def upgrade() -> None:
    """Remove the legacy bypass column so MainAgent renders from prompt blocks.

    ``MainAgent`` no longer carries a decorator-built ``system_prompt``. Tenant
    identity belongs in ``brand_profile`` / ``company_context`` and prompt
    customization belongs in ``prompt_blocks`` / ``prompt_configs``. Leaving an
    old value here causes runtime to skip the prompt-block builder entirely.

    This migration is intentionally irreversible: once the stale override is
    cleared, the previous prompt body cannot be reconstructed from schema state.
    """
    try:
        result = op.get_bind().exec_driver_sql(
            """
            UPDATE agents
            SET system_prompt = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE lower(name) = lower('MainAgent')
              AND is_system_agent IS TRUE
              AND system_prompt IS NOT NULL
            RETURNING 1
            """
        )
        cleared_count = len(result.fetchall())
    except Exception:
        logger.exception("Failed to clear legacy MainAgent system_prompt override rows")
        raise

    logger.info("Cleared %s legacy MainAgent system_prompt override row(s)", cleared_count)


def downgrade() -> None:
    """No-op: the old prompt body is not reconstructable from schema state."""
