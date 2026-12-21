"""Add prompt_configs table for persisted prompt assembly overrides.

Revision ID: 0018_prompt_configs
Revises: 0017_add_memory_blocks
Create Date: 2026-04-10
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0018_prompt_configs"
down_revision = "0017_add_memory_blocks"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.create_table(
        "prompt_configs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column(
            "agent_id",
            sa.String(255),
            sa.ForeignKey("agents.agent_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("user_id", sa.String(255), nullable=True),
        sa.Column("block_ids", postgresql.JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("custom_instructions", sa.Text(), nullable=True),
        sa.Column("created_by_user_id", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("idx_prompt_configs_agent_user", "prompt_configs", ["agent_id", "user_id"], unique=True)
    op.create_index(
        "idx_prompt_configs_tenant_default",
        "prompt_configs",
        ["agent_id"],
        unique=True,
        postgresql_where=sa.text("user_id IS NULL"),
    )
    op.create_index("idx_prompt_configs_user_id", "prompt_configs", ["user_id"])


def downgrade() -> None:
    op.drop_index("idx_prompt_configs_user_id", table_name="prompt_configs")
    op.drop_index("idx_prompt_configs_tenant_default", table_name="prompt_configs")
    op.drop_index("idx_prompt_configs_agent_user", table_name="prompt_configs")
    op.drop_table("prompt_configs")
