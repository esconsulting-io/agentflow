"""Add goal details-updated events.

Revision ID: 0121_goal_details_updated_event
Revises: 0120_goal_deadline_and_journal_events
Create Date: 2026-07-03
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0121_goal_details_updated_event"
down_revision = "0120_goal_deadline_and_journal_events"
branch_labels = None
depends_on = None
backward_compatible = False

GOAL_EVENT_TYPES_WITH_DETAILS = (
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
GOAL_EVENT_TYPES_BEFORE_DETAILS = (
    "'created', "
    "'checkpointed', "
    "'paused', "
    "'resumed', "
    "'reopened', "
    "'archived', "
    "'criteria_updated', "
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
        f"event_type IN ({GOAL_EVENT_TYPES_WITH_DETAILS})",
    )


def downgrade() -> None:
    details_events = op.get_bind().scalar(
        sa.text("SELECT COUNT(*) FROM goal_events WHERE event_type = 'details_updated'")
    )
    if details_events:
        raise RuntimeError(
            "Cannot downgrade 0121_goal_details_updated_event while goal_events contains details_updated rows."
        )
    op.drop_constraint("check_goal_events_event_type", "goal_events", type_="check")
    op.create_check_constraint(
        "check_goal_events_event_type",
        "goal_events",
        f"event_type IN ({GOAL_EVENT_TYPES_BEFORE_DETAILS})",
    )
