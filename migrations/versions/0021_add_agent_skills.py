"""Add agent_skills junction table for per-agent skill assignments.

Revision ID: 0021_add_agent_skills
Revises: 0020_injection_lookup_idx
Create Date: 2026-04-19
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0021_add_agent_skills"
down_revision = "0020_injection_lookup_idx"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.create_table(
        "agent_skills",
        sa.Column(
            "agent_id",
            sa.String(255),
            sa.ForeignKey("agents.agent_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("skill_name", sa.String(64), primary_key=True),
        sa.Column("config", postgresql.JSONB(), server_default="{}", nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("idx_agent_skills_agent", "agent_skills", ["agent_id"])
    op.create_index("idx_agent_skills_active", "agent_skills", ["is_active"])


def downgrade() -> None:
    op.drop_index("idx_agent_skills_active", table_name="agent_skills")
    op.drop_index("idx_agent_skills_agent", table_name="agent_skills")
    op.drop_table("agent_skills")
