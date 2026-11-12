"""Add AgentFlow helper assignments.

Revision ID: 0161_add_agentflow_helper_models
Revises: 0160_curate_openrouter_default_models
Create Date: 2026-07-25
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0161_add_agentflow_helper_models"
down_revision = "0160_curate_openrouter_default_models"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    # An empty assignment: every helper runs on the model waterfall.
    default = sa.text("'{}'::jsonb")
    op.add_column(
        "tenant_config",
        sa.Column("llm_helper_models", postgresql.JSONB(), nullable=False, server_default=default),
    )


def downgrade() -> None:
    op.drop_column("tenant_config", "llm_helper_models")
