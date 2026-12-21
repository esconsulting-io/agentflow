"""Add latency-focused conversation indexes.

Revision ID: 0096_latency_indexes
Revises: 0095_mcp_credentials_auth_type
Create Date: 2026-06-11
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0096_latency_indexes"
down_revision = "0095_mcp_credentials_auth_type"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.create_index(
        "idx_conversations_active_updated_at",
        "conversations",
        [sa.text("updated_at DESC")],
        postgresql_where=sa.text("is_active"),
    )
    op.create_index(
        "idx_cp_visible_messages",
        "conversation_parts",
        [sa.text("conversation_id"), sa.text("seq")],
        postgresql_where=sa.text(
            "replaced_at IS NULL "
            "AND parent_call_id IS NULL "
            "AND part_type IN ('user', 'agent_text') "
            "AND NOT COALESCE(LOWER(TRIM(extra_metadata->>'ui_hidden')) IN ('true', '1', 'yes'), false) "
            "AND NOT COALESCE(LOWER(TRIM(extra_metadata->>'hidden')) IN ('true', '1', 'yes'), false) "
            "AND NOT COALESCE(LOWER(TRIM(extra_metadata->>'injected')) IN ('true', '1', 'yes'), false)"
        ),
    )


def downgrade() -> None:
    op.drop_index("idx_conversations_active_updated_at", table_name="conversations")
    op.drop_index("idx_cp_visible_messages", table_name="conversation_parts")
