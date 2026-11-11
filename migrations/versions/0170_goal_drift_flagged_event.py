"""Add advisory goal drift events.

Revision ID: 0170_goal_drift_flagged_event
Revises: 0169_batch_job_claim_fencing
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0170_goal_drift_flagged_event"
down_revision = "0169_batch_job_claim_fencing"
branch_labels = None
depends_on = None
backward_compatible = False

GOAL_EVENT_TYPES_WITH_DRIFT = (
    "'created', "
    "'checkpointed', "
    "'paused', "
    "'resumed', "
    "'reopened', "
    "'archived', "
    "'criteria_updated', "
    "'details_updated', "
    "'journal_updated', "
    "'continuation_started', "
    "'continuation_closed', "
    "'continuation_requested', "
    "'continuation_ignored', "
    "'drift_flagged'"
)
GOAL_EVENT_TYPES_BEFORE_DRIFT = (
    "'created', "
    "'checkpointed', "
    "'paused', "
    "'resumed', "
    "'reopened', "
    "'archived', "
    "'criteria_updated', "
    "'details_updated', "
    "'journal_updated', "
    "'continuation_started', "
    "'continuation_closed', "
    "'continuation_requested', "
    "'continuation_ignored'"
)


def upgrade() -> None:
    op.drop_constraint("check_goal_events_event_type", "goal_events", type_="check")
    op.create_check_constraint(
        "check_goal_events_event_type",
        "goal_events",
        f"event_type IN ({GOAL_EVENT_TYPES_WITH_DRIFT})",
    )


def downgrade() -> None:
    drift_events = op.get_bind().scalar(sa.text("SELECT COUNT(*) FROM goal_events WHERE event_type = 'drift_flagged'"))
    if drift_events:
        raise RuntimeError(
            "Cannot downgrade 0170_goal_drift_flagged_event while goal_events contains drift_flagged rows."
        )
    op.drop_constraint("check_goal_events_event_type", "goal_events", type_="check")
    op.create_check_constraint(
        "check_goal_events_event_type",
        "goal_events",
        f"event_type IN ({GOAL_EVENT_TYPES_BEFORE_DRIFT})",
    )
