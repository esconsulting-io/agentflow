"""Add tenant prompt guardrail configuration.

Revision ID: 0110_prompt_guardrails
Revises: 0109_merge_scoped_storage_heads
Create Date: 2026-07-01
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0110_prompt_guardrails"
down_revision = "0109_merge_scoped_storage_heads"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.add_column(
        "tenant_config",
        sa.Column(
            "guardrails",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )
    op.create_check_constraint(
        "check_tenant_config_guardrails_object",
        "tenant_config",
        "jsonb_typeof(guardrails) = 'object'",
    )


def downgrade() -> None:
    op.drop_constraint("check_tenant_config_guardrails_object", "tenant_config", type_="check")
    op.drop_column("tenant_config", "guardrails")
