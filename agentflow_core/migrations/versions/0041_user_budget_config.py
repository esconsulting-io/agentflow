"""Add per-user LLM budget configuration.

Revision ID: 0041_user_budget_config
Revises: 0040_conversation_runs_markers
Create Date: 2026-04-27
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0041_user_budget_config"
down_revision = "0040_conversation_runs_markers"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS user_budget_config (
                user_id              VARCHAR(255) PRIMARY KEY,
                monthly_budget_usd   NUMERIC(10, 2) NULL,
                updated_by_user_id   VARCHAR(255) NULL,
                created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """
        )
    )
    op.execute(
        sa.text("CREATE INDEX IF NOT EXISTS idx_user_budget_config_updated_at ON user_budget_config (updated_at DESC);")
    )


def downgrade() -> None:
    op.execute(sa.text("DROP INDEX IF EXISTS idx_user_budget_config_updated_at;"))
    op.execute(sa.text("DROP TABLE IF EXISTS user_budget_config;"))
