"""Add goal deadlines and journal events.

Revision ID: 0120_goal_deadline_and_journal_events
Revises: 0119_drop_agent_planning_capability
Create Date: 2026-07-03
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0120_goal_deadline_and_journal_events"
down_revision = "0119_drop_agent_planning_capability"
branch_labels = None
depends_on = None
backward_compatible = False

GOAL_EVENT_TYPES_WITH_JOURNAL = (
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
GOAL_EVENT_TYPES_BEFORE_JOURNAL = (
    "'created', "
    "'checkpointed', "
    "'paused', "
    "'resumed', "
    "'reopened', "
    "'archived', "
    "'criteria_updated', "
    "'continuation_started', "
    "'continuation_closed', "
    "'continuation_requested', "
    "'continuation_ignored'"
)


def upgrade() -> None:
    op.add_column("goal_runs", sa.Column("deadline_at", sa.DateTime(), nullable=True))
    op.create_index(
        "idx_goal_runs_active_deadline",
        "goal_runs",
        ["deadline_at"],
        postgresql_where=sa.text(
            "deadline_at IS NOT NULL "
            "AND archived_at IS NULL "
            "AND status IN ('in_progress', 'waiting', 'blocked', 'paused')"
        ),
    )
    op.drop_constraint("check_goal_events_event_type", "goal_events", type_="check")
    op.create_check_constraint(
        "check_goal_events_event_type",
        "goal_events",
        f"event_type IN ({GOAL_EVENT_TYPES_WITH_JOURNAL})",
    )


def downgrade() -> None:
    journal_events = op.get_bind().scalar(
        sa.text("SELECT COUNT(*) FROM goal_events WHERE event_type = 'journal_updated'")
    )
    if journal_events:
        raise RuntimeError(
            "Cannot downgrade 0120_goal_deadline_and_journal_events while goal_events contains journal_updated rows."
        )
    op.drop_constraint("check_goal_events_event_type", "goal_events", type_="check")
    op.create_check_constraint(
        "check_goal_events_event_type",
        "goal_events",
        f"event_type IN ({GOAL_EVENT_TYPES_BEFORE_JOURNAL})",
    )
    op.drop_index("idx_goal_runs_active_deadline", table_name="goal_runs")
    op.drop_column("goal_runs", "deadline_at")
