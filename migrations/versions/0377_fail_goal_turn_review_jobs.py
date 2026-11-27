"""Fail pending ``goal_turn_review`` batch jobs.

No worker handles the ``goal_turn_review`` operation, so a job that is still queued or processing would never reach
a terminal state. Each one is failed. The goal events those reviews wrote (``drift_flagged``) are kept and still
render in goal timelines and conversation history.

Downgrade does nothing: failed jobs stay failed.

``backward_compatible = True``: the schema is unchanged, so the previous release runs on it as before.

Revision ID: 0377_fail_goal_turn_review_jobs
Revises: 0375_agent_mcp_exposures
Create Date: 2026-11-26
"""

from alembic import op
import sqlalchemy as sa

revision = "0377_fail_goal_turn_review_jobs"
down_revision = "0375_agent_mcp_exposures"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            UPDATE batch_jobs
            SET status = 'failed',
                processed_items = total_items,
                error = 'Goal turn review was removed.',
                completed_at = now(),
                claim_token = NULL,
                claim_started_at = NULL,
                claim_owner_id = NULL,
                lease_expires_at = NULL,
                heartbeat_at = NULL
            WHERE metadata->>'operation' = 'goal_turn_review'
              AND status IN ('queued', 'processing')
            """
        )
    )


def downgrade() -> None:
    pass
