"""Resolve question reminders left active after their run was cancelled.

Revision ID: 0392_stopped_question_markers
Revises: 0391_automation_chart_shared
"""

from alembic import op

revision = "0392_stopped_question_markers"
down_revision = "0391_automation_chart_shared"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute(
        """
        UPDATE conversation_markers AS marker
        SET state = 'resolved',
            resolved_at = CURRENT_TIMESTAMP AT TIME ZONE 'UTC',
            updated_at = CURRENT_TIMESTAMP AT TIME ZONE 'UTC'
        FROM conversation_runs AS run
        WHERE marker.conversation_id = run.conversation_id
          AND marker.value ->> 'run_id' = run.id
          AND marker.kind = 'needs_reply'
          AND marker.state = 'active'
          AND marker.source_type = 'question_request'
          AND run.status = 'cancelled'
        """
    )


def downgrade() -> None:
    """Preserve resolved reminders when rolling back application code."""
