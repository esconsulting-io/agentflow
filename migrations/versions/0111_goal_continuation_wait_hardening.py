"""Relax goal continuation wait indexing.

Revision ID: 0111_goal_continuation_wait_hardening
Revises: 0110_prompt_guardrails
Create Date: 2026-07-01
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0111_goal_continuation_wait_hardening"
down_revision = "0110_prompt_guardrails"
branch_labels = None
depends_on = None
backward_compatible = False

GOAL_EVENT_TYPES_WITH_REOPEN_AND_CRITERIA = (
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
GOAL_EVENT_TYPES_BEFORE_REOPEN_AND_CRITERIA = (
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
    op.add_column("goal_continuations", sa.Column("wait_kind", sa.String(length=32), nullable=True))
    op.add_column("goal_continuations", sa.Column("expected_fire_at", sa.DateTime(), nullable=True))
    op.add_column("goal_continuations", sa.Column("health_check_at", sa.DateTime(), nullable=True))
    op.execute(
        "UPDATE goal_continuations "
        "SET health_check_at = updated_at + INTERVAL '7 days' "
        "WHERE status = 'active' AND health_check_at IS NULL"
    )
    op.create_check_constraint(
        "check_goal_continuations_wait_kind",
        "goal_continuations",
        "wait_kind IS NULL OR wait_kind IN ('delay', 'wait_until', 'wait_for_any')",
    )
    op.drop_constraint("check_goal_events_event_type", "goal_events", type_="check")
    op.create_check_constraint(
        "check_goal_events_event_type",
        "goal_events",
        f"event_type IN ({GOAL_EVENT_TYPES_WITH_REOPEN_AND_CRITERIA})",
    )
    op.execute("DROP INDEX IF EXISTS uq_goal_continuations_one_active_per_goal_version")
    op.execute("CREATE INDEX IF NOT EXISTS idx_goal_events_goal_sequence ON goal_events (goal_id, sequence)")
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_goal_continuations_active_health "
        "ON goal_continuations (health_check_at, created_at) WHERE status = 'active'"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_goal_continuations_active_health")
    op.drop_constraint("check_goal_events_event_type", "goal_events", type_="check")
    op.execute("UPDATE goal_events SET event_type = 'resumed' WHERE event_type = 'reopened'")
    op.execute("UPDATE goal_events SET event_type = 'checkpointed' WHERE event_type = 'criteria_updated'")
    op.create_check_constraint(
        "check_goal_events_event_type",
        "goal_events",
        f"event_type IN ({GOAL_EVENT_TYPES_BEFORE_REOPEN_AND_CRITERIA})",
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_goal_continuations_one_active_per_goal_version "
        "ON goal_continuations (goal_id, goal_version) WHERE status = 'active'"
    )
    op.execute("CREATE INDEX IF NOT EXISTS idx_goal_events_goal_sequence ON goal_events (goal_id, sequence)")
    op.drop_constraint("check_goal_continuations_wait_kind", "goal_continuations", type_="check")
    op.drop_column("goal_continuations", "health_check_at")
    op.drop_column("goal_continuations", "expected_fire_at")
    op.drop_column("goal_continuations", "wait_kind")
