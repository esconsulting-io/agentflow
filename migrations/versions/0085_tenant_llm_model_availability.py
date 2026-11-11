"""Add tenant-wide LLM model availability settings.

Revision ID: 0085_tenant_llm_model_availability
Revises: 0084_agent_system_flag
Create Date: 2026-06-04
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0085_tenant_llm_model_availability"
down_revision = "0084_agent_system_flag"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            ALTER TABLE tenant_config
                ADD COLUMN IF NOT EXISTS llm_disabled_providers JSONB NOT NULL DEFAULT '[]'::jsonb,
                ADD COLUMN IF NOT EXISTS llm_disabled_models JSONB NOT NULL DEFAULT '[]'::jsonb;
            """
        )
    )


def downgrade() -> None:
    op.drop_column("tenant_config", "llm_disabled_models")
    op.drop_column("tenant_config", "llm_disabled_providers")
