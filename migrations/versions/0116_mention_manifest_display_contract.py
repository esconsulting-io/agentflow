"""Add mention hover manifest config.

Revision ID: 0116_mention_manifest_display_contract
Revises: 0115_usage_metrics_indexes
Create Date: 2026-07-02 00:00:00.000000
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0116_mention_manifest_display_contract"
down_revision = "0115_usage_metrics_indexes"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.add_column(
        "mention_types",
        sa.Column(
            "hover_config",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )
    op.execute("UPDATE mention_types SET hover_config = '{}'::jsonb WHERE hover_config IS NULL")
    op.alter_column("mention_types", "hover_config", nullable=False)


def downgrade() -> None:
    op.drop_column("mention_types", "hover_config")
