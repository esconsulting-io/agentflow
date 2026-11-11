"""Add agent_artifacts junction table for per-agent artifact assignments.

Revision ID: 0022_add_agent_artifacts
Revises: 0021_add_agent_skills
Create Date: 2026-04-19
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0022_add_agent_artifacts"
down_revision = "0021_add_agent_skills"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.create_table(
        "agent_artifacts",
        sa.Column(
            "agent_id",
            sa.String(255),
            sa.ForeignKey("agents.agent_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("artifact_name", sa.String(64), primary_key=True),
        sa.Column("config", postgresql.JSONB(), server_default="{}", nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("idx_agent_artifacts_agent", "agent_artifacts", ["agent_id"])
    op.create_index("idx_agent_artifacts_active", "agent_artifacts", ["is_active"])


def downgrade() -> None:
    op.drop_index("idx_agent_artifacts_active", table_name="agent_artifacts")
    op.drop_index("idx_agent_artifacts_agent", table_name="agent_artifacts")
    op.drop_table("agent_artifacts")
