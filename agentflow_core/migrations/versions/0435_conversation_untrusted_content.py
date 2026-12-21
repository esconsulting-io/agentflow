"""Record which tools brought untrusted content into each conversation.

Only creates one new table. No existing table is altered or locked.

Revision ID: 0435_conversation_untrusted_content
Revises: 0434_workspace_key_connections
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0435_conversation_untrusted_content"
down_revision = "0434_workspace_key_connections"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.create_table(
        "conversation_untrusted_content",
        sa.Column(
            "conversation_id",
            sa.String(255),
            sa.ForeignKey("conversations.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("tool_name", sa.String(255), primary_key=True),
        sa.Column("content_trust", sa.String(64), primary_key=True),
        sa.Column("first_call_id", sa.String(255), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "tool_name <> '' AND content_trust <> '' AND first_call_id <> ''",
            name="check_conversation_untrusted_content_text",
        ),
    )


def downgrade() -> None:
    op.drop_table("conversation_untrusted_content")
