"""Support priority polls without sorting the tenant's runnable backlog."""

from alembic import op
import sqlalchemy as sa

revision = "0400_batch_queue_priority"
down_revision = "0399_tool_operation_receipts"
branch_labels = None
depends_on = None
backward_compatible = True

_INDEX = "idx_batch_jobs_queued_dispatch_priority"


def upgrade() -> None:
    with op.get_context().autocommit_block():
        valid = op.get_bind().scalar(
            sa.text("SELECT indisvalid FROM pg_index WHERE indexrelid=to_regclass(:name)"), {"name": _INDEX}
        )
        if valid is False:
            op.execute(f"DROP INDEX CONCURRENTLY {_INDEX}")
        op.execute(f"""CREATE INDEX CONCURRENTLY IF NOT EXISTS {_INDEX} ON batch_jobs (
            (metadata->>'tenant_id'),
            (CASE WHEN metadata->>'operation' IN ('artifact_action_follow_up', 'background_completion_follow_up',
             'child_message_wake', 'goal_check_now', 'question_answer_follow_up', 'slack_turn', 'teams_turn')
             THEN 0 ELSE 1 END),
            created_at, id
        ) INCLUDE (run_after) WHERE status='queued'""")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_INDEX}")
