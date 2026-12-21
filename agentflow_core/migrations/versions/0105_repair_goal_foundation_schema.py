"""Repair pre-release goal foundation schema drift.

Revision ID: 0105_repair_goal_foundation_schema
Revises: 0104_goals_foundation
Create Date: 2026-06-21
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0105_repair_goal_foundation_schema"
down_revision = "0104_goals_foundation"
branch_labels = None
depends_on = None
backward_compatible = False


GOAL_RUN_STATUSES = "'in_progress', 'waiting', 'blocked', 'paused', 'completed', 'cancelled'"
GOAL_OPEN_STATUS_SQL = "status IN ('in_progress', 'waiting', 'blocked', 'paused') AND archived_at IS NULL"
GOAL_EVENT_TYPES = (
    "'created', "
    "'checkpointed', "
    "'paused', "
    "'resumed', "
    "'archived', "
    "'continuation_started', "
    "'continuation_closed', "
    "'continuation_requested', "
    "'continuation_ignored'"
)


def upgrade() -> None:
    op.execute("ALTER TABLE goal_runs ADD COLUMN IF NOT EXISTS archived_at TIMESTAMP")

    op.drop_index("uq_goal_runs_one_open_per_conversation", table_name="goal_runs", if_exists=True)

    op.drop_constraint("check_goal_runs_status", "goal_runs", type_="check")
    op.execute("UPDATE goal_runs SET status = 'waiting' WHERE status = 'needs_user'")
    op.create_check_constraint(
        "check_goal_runs_status",
        "goal_runs",
        f"status IN ({GOAL_RUN_STATUSES})",
    )

    op.drop_constraint("check_goal_events_status_values", "goal_events", type_="check")
    op.execute("UPDATE goal_events SET from_status = 'waiting' WHERE from_status = 'needs_user'")
    op.execute("UPDATE goal_events SET to_status = 'waiting' WHERE to_status = 'needs_user'")
    op.drop_constraint("check_goal_events_event_type", "goal_events", type_="check")
    op.execute(
        """
        UPDATE goal_events
        SET event_type = CASE event_type
            WHEN 'wake_received' THEN 'continuation_requested'
            WHEN 'wake_ignored' THEN 'continuation_ignored'
            WHEN 'binding_changed' THEN 'continuation_started'
            WHEN 'runner_failed' THEN 'continuation_closed'
            ELSE event_type
        END
        WHERE event_type IN ('wake_received', 'wake_ignored', 'binding_changed', 'runner_failed')
        """
    )
    op.create_check_constraint(
        "check_goal_events_status_values",
        "goal_events",
        f"(from_status IS NULL OR from_status IN ({GOAL_RUN_STATUSES})) "
        f"AND (to_status IS NULL OR to_status IN ({GOAL_RUN_STATUSES}))",
    )
    op.create_check_constraint(
        "check_goal_events_event_type",
        "goal_events",
        f"event_type IN ({GOAL_EVENT_TYPES})",
    )

    op.create_index(
        "uq_goal_runs_one_open_per_conversation",
        "goal_runs",
        ["conversation_id"],
        unique=True,
        postgresql_where=sa.text(GOAL_OPEN_STATUS_SQL),
    )


def downgrade() -> None:
    op.drop_index("uq_goal_runs_one_open_per_conversation", table_name="goal_runs")

    op.drop_constraint("check_goal_events_event_type", "goal_events", type_="check")
    op.create_check_constraint(
        "check_goal_events_event_type",
        "goal_events",
        "event_type IN ("
        "'created', "
        "'checkpointed', "
        "'wake_received', "
        "'wake_ignored', "
        "'binding_changed', "
        "'runner_failed'"
        ")",
    )
    op.drop_constraint("check_goal_events_status_values", "goal_events", type_="check")
    op.create_check_constraint(
        "check_goal_events_status_values",
        "goal_events",
        "((from_status IS NULL OR from_status IN ('in_progress', 'waiting', 'needs_user', 'blocked', "
        "'completed', 'cancelled')) AND (to_status IS NULL OR to_status IN ('in_progress', 'waiting', "
        "'needs_user', 'blocked', 'completed', 'cancelled')))",
    )

    op.drop_constraint("check_goal_runs_status", "goal_runs", type_="check")
    op.create_check_constraint(
        "check_goal_runs_status",
        "goal_runs",
        "status IN ('in_progress', 'waiting', 'needs_user', 'blocked', 'completed', 'cancelled')",
    )
    op.create_index(
        "uq_goal_runs_one_open_per_conversation",
        "goal_runs",
        ["conversation_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('in_progress', 'waiting', 'needs_user', 'blocked')"),
    )
