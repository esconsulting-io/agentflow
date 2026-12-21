"""Allow durable assistant streaming states.

Revision ID: 0033_assistant_message_stream_states
Revises: 0032_conversation_part_feedback
Create Date: 2026-04-25
"""

from __future__ import annotations

from alembic import op

revision = "0033_assistant_message_stream_states"
down_revision = "0032_conversation_part_feedback"
branch_labels = None
depends_on = None
backward_compatible = False


_OLD_STATUS_CHECK = "status IS NULL OR status IN ('queued', 'running', 'completed', 'failed', 'cancelled')"
_NEW_STATUS_CHECK = (
    "status IS NULL OR status IN ("
    "'queued', "
    "'running', "
    "'streaming', "
    "'completed', "
    "'failed', "
    "'cancelled', "
    "'failed_partial', "
    "'cancelled_partial'"
    ")"
)


def upgrade() -> None:
    op.drop_constraint("check_part_status", "conversation_parts", type_="check")
    op.create_check_constraint("check_part_status", "conversation_parts", _NEW_STATUS_CHECK)


def downgrade() -> None:
    op.execute(
        """
        UPDATE conversation_parts
        SET status = CASE
            WHEN status = 'streaming' THEN 'running'
            WHEN status = 'failed_partial' THEN 'failed'
            WHEN status = 'cancelled_partial' THEN 'cancelled'
            ELSE status
        END
        WHERE status IN ('streaming', 'failed_partial', 'cancelled_partial')
        """
    )
    op.drop_constraint("check_part_status", "conversation_parts", type_="check")
    op.create_check_constraint("check_part_status", "conversation_parts", _OLD_STATUS_CHECK)
