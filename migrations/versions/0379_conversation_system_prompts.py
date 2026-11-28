"""Store each conversation agent scope's rendered system message.

A conversation renders its system message once per agent scope (the root agent, and each sub-agent scope on its
first invocation) and reuses those exact bytes for every later request. Existing conversations have no row; their
next request renders and stores one.

``backward_compatible = True``: the previous release never reads the table.

Revision ID: 0379_conversation_system_prompts
Revises: 0382_migrate_retired_canvas_skill_requirements
Create Date: 2026-11-24
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0379_conversation_system_prompts"
down_revision = "0382_migrate_retired_canvas_skill_requirements"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.create_table(
        "conversation_system_prompts",
        sa.Column(
            "conversation_id",
            sa.String(255),
            sa.ForeignKey("conversations.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("scope_key", sa.String(64), primary_key=True),
        sa.Column("user_id", sa.String(255), nullable=False),
        sa.Column("agent_key", sa.Text(), nullable=False),
        sa.Column("delegated", sa.Boolean(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("cache_breakpoint_offsets", postgresql.JSONB(), nullable=False),
        sa.Column("block_names", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
    )
    op.create_index(
        "idx_conversation_system_prompts_latest_root",
        "conversation_system_prompts",
        ["conversation_id", "user_id", "agent_key", "created_at"],
        postgresql_where=sa.text("NOT delegated"),
    )


def downgrade() -> None:
    # Stored prompts are dropped; a conversation re-renders and stores its prompt on its next request after upgrade.
    op.drop_table("conversation_system_prompts")
