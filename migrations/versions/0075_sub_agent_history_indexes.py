"""Add indexes for scoped sub-agent history lookups.

Revision ID: 0075_sub_agent_history_indexes
Revises: 0074_slack_agent_integrations
Create Date: 2026-05-26
"""

from alembic import op
import sqlalchemy as sa

revision = "0075_sub_agent_history_indexes"
down_revision = "0074_slack_agent_integrations"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(
            sa.text(
                """
                CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_cp_active_sub_agent_history
                ON conversation_parts (conversation_id, tool_name, seq)
                WHERE replaced_at IS NULL
                  AND part_type = 'sub_agent_request';
                """
            )
        )
        op.execute(
            sa.text(
                """
                CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_cp_active_parent_children_seq
                ON conversation_parts (conversation_id, parent_call_id, seq)
                WHERE replaced_at IS NULL
                  AND parent_call_id IS NOT NULL;
                """
            )
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(sa.text("DROP INDEX CONCURRENTLY IF EXISTS idx_cp_active_parent_children_seq;"))
        op.execute(sa.text("DROP INDEX CONCURRENTLY IF EXISTS idx_cp_active_sub_agent_history;"))
