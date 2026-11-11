"""Add durable goal tables.

Revision ID: 0104_goals_foundation
Revises: 0104_agent_lab_origin_types
Create Date: 2026-06-18
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0104_goals_foundation"
down_revision = "0104_agent_lab_origin_types"
branch_labels = None
depends_on = None
backward_compatible = False


GOAL_RUN_STATUSES = "'in_progress', 'waiting', 'blocked', 'paused', 'completed', 'cancelled'"
GOAL_OPEN_STATUS_SQL = "status IN ('in_progress', 'waiting', 'blocked', 'paused') AND archived_at IS NULL"
GOAL_CONTINUATION_STATUSES = "'active', 'completed', 'cancelled', 'failed'"
GOAL_ACTIVE_CONTINUATION_STATUS_SQL = "status = 'active'"
MARKER_SOURCE_TYPE_WITH_GOAL_CHECK = (
    "source_type IS NULL OR source_type IN ('approval_request', 'question_request', 'artifact', 'goal')"
)
MARKER_SOURCE_TYPE_WITHOUT_GOAL_CHECK = (
    "source_type IS NULL OR source_type IN ('approval_request', 'question_request', 'artifact')"
)


def upgrade() -> None:
    op.drop_constraint("check_conversation_marker_source_type", "conversation_markers", type_="check")
    op.create_check_constraint(
        "check_conversation_marker_source_type",
        "conversation_markers",
        MARKER_SOURCE_TYPE_WITH_GOAL_CHECK,
    )

    op.create_table(
        "goal_runs",
        sa.Column("id", sa.String(length=255), primary_key=True),
        sa.Column(
            "conversation_id",
            sa.String(length=255),
            sa.ForeignKey("conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("created_by_user_id", sa.String(length=255), nullable=True),
        sa.Column("objective", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=32), server_default="in_progress", nullable=False),
        sa.Column("version", sa.BigInteger(), server_default="1", nullable=False),
        sa.Column("current_summary", sa.Text(), nullable=True),
        sa.Column("current_status_message", sa.Text(), nullable=True),
        sa.Column("extra_metadata", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(), nullable=True),
        sa.Column("archived_at", sa.DateTime(), nullable=True),
        sa.CheckConstraint("btrim(objective) <> ''", name="check_goal_runs_objective_nonempty"),
        sa.CheckConstraint("version >= 1", name="check_goal_runs_version_positive"),
        sa.CheckConstraint(f"status IN ({GOAL_RUN_STATUSES})", name="check_goal_runs_status"),
        sa.CheckConstraint("jsonb_typeof(extra_metadata) = 'object'", name="check_goal_runs_metadata_object"),
    )
    op.create_index("idx_goal_runs_conversation", "goal_runs", ["conversation_id"])
    op.create_index("idx_goal_runs_status", "goal_runs", ["status"])
    op.create_index(
        "uq_goal_runs_one_open_per_conversation",
        "goal_runs",
        ["conversation_id"],
        unique=True,
        postgresql_where=sa.text(GOAL_OPEN_STATUS_SQL),
    )

    op.create_table(
        "goal_criteria",
        sa.Column("id", sa.String(length=255), primary_key=True),
        sa.Column(
            "goal_id",
            sa.String(length=255),
            sa.ForeignKey("goal_runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("title", sa.String(length=500), nullable=False),
        sa.Column("status", sa.String(length=32), server_default="pending", nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("evidence", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("extra_metadata", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("btrim(title) <> ''", name="check_goal_criteria_title_nonempty"),
        sa.CheckConstraint("ordinal >= 0", name="check_goal_criteria_ordinal_nonnegative"),
        sa.CheckConstraint(
            "status IN ('pending', 'in_progress', 'satisfied', 'failed', 'skipped')",
            name="check_goal_criteria_status",
        ),
        sa.CheckConstraint("jsonb_typeof(evidence) = 'array'", name="check_goal_criteria_evidence_array"),
        sa.CheckConstraint("jsonb_typeof(extra_metadata) = 'object'", name="check_goal_criteria_metadata_object"),
    )
    op.create_index("idx_goal_criteria_goal", "goal_criteria", ["goal_id"])
    op.create_index("uq_goal_criteria_goal_ordinal", "goal_criteria", ["goal_id", "ordinal"], unique=True)

    op.create_table(
        "goal_continuations",
        sa.Column("id", sa.String(length=255), primary_key=True),
        sa.Column(
            "goal_id",
            sa.String(length=255),
            sa.ForeignKey("goal_runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "conversation_id",
            sa.String(length=255),
            sa.ForeignKey("conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("goal_version", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(length=32), server_default="active", nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("workflow_id", sa.String(length=255), nullable=True),
        sa.Column("workflow_run_id", sa.String(length=255), nullable=True),
        sa.Column("expected_event", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("idempotency_key", sa.String(length=255), nullable=True),
        sa.Column("extra_metadata", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(), nullable=True),
        sa.Column("failed_at", sa.DateTime(), nullable=True),
        sa.CheckConstraint("goal_version >= 1", name="check_goal_continuations_goal_version_positive"),
        sa.CheckConstraint(f"status IN ({GOAL_CONTINUATION_STATUSES})", name="check_goal_continuations_status"),
        sa.CheckConstraint("btrim(summary) <> ''", name="check_goal_continuations_summary_nonempty"),
        sa.CheckConstraint("jsonb_typeof(expected_event) = 'object'", name="check_goal_continuations_event_object"),
        sa.CheckConstraint("jsonb_typeof(extra_metadata) = 'object'", name="check_goal_continuations_metadata_object"),
    )
    op.create_index("idx_goal_continuations_goal", "goal_continuations", ["goal_id"])
    op.create_index(
        "idx_goal_continuations_conversation_status",
        "goal_continuations",
        ["conversation_id", "status", "updated_at"],
    )
    op.create_index(
        "uq_goal_continuations_one_active_per_goal_version",
        "goal_continuations",
        ["goal_id", "goal_version"],
        unique=True,
        postgresql_where=sa.text(GOAL_ACTIVE_CONTINUATION_STATUS_SQL),
    )
    op.create_index(
        "uq_goal_continuations_goal_idempotency_key",
        "goal_continuations",
        ["goal_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.create_index(
        "idx_goal_continuations_workflow_run",
        "goal_continuations",
        ["workflow_run_id"],
        postgresql_where=sa.text("workflow_run_id IS NOT NULL"),
    )

    op.create_table(
        "goal_events",
        sa.Column("id", sa.String(length=255), primary_key=True),
        sa.Column(
            "goal_id",
            sa.String(length=255),
            sa.ForeignKey("goal_runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "conversation_id",
            sa.String(length=255),
            sa.ForeignKey("conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("sequence", sa.BigInteger(), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("actor_type", sa.String(length=32), nullable=False),
        sa.Column("actor_id", sa.String(length=255), nullable=True),
        sa.Column("from_status", sa.String(length=32), nullable=True),
        sa.Column("to_status", sa.String(length=32), nullable=True),
        sa.Column("from_version", sa.BigInteger(), nullable=True),
        sa.Column("to_version", sa.BigInteger(), nullable=True),
        sa.Column("source_event_id", sa.String(length=255), nullable=True),
        sa.Column("idempotency_key", sa.String(length=255), nullable=True),
        sa.Column("payload", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("evidence", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("sequence >= 1", name="check_goal_events_sequence_positive"),
        sa.CheckConstraint(
            "event_type IN ("
            "'created', "
            "'checkpointed', "
            "'paused', "
            "'resumed', "
            "'archived', "
            "'continuation_started', "
            "'continuation_closed', "
            "'continuation_requested', "
            "'continuation_ignored'"
            ")",
            name="check_goal_events_event_type",
        ),
        sa.CheckConstraint(
            "actor_type IN ('user', 'agent', 'system', 'workflow')", name="check_goal_events_actor_type"
        ),
        sa.CheckConstraint(
            f"(from_status IS NULL OR from_status IN ({GOAL_RUN_STATUSES})) "
            f"AND (to_status IS NULL OR to_status IN ({GOAL_RUN_STATUSES}))",
            name="check_goal_events_status_values",
        ),
        sa.CheckConstraint("from_version IS NULL OR from_version >= 1", name="check_goal_events_from_version"),
        sa.CheckConstraint("to_version IS NULL OR to_version >= 1", name="check_goal_events_to_version"),
        sa.CheckConstraint("jsonb_typeof(payload) = 'object'", name="check_goal_events_payload_object"),
        sa.CheckConstraint("jsonb_typeof(evidence) = 'array'", name="check_goal_events_evidence_array"),
    )
    op.create_index("idx_goal_events_goal_sequence", "goal_events", ["goal_id", "sequence"])
    op.create_index("uq_goal_events_goal_sequence", "goal_events", ["goal_id", "sequence"], unique=True)
    op.create_index("idx_goal_events_conversation_created", "goal_events", ["conversation_id", "created_at"])
    op.create_index(
        "uq_goal_events_goal_idempotency_key",
        "goal_events",
        ["goal_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.create_index(
        "idx_goal_events_source_event",
        "goal_events",
        ["source_event_id"],
        postgresql_where=sa.text("source_event_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.execute("DELETE FROM conversation_markers WHERE source_type = 'goal'")
    op.drop_constraint("check_conversation_marker_source_type", "conversation_markers", type_="check")
    op.create_check_constraint(
        "check_conversation_marker_source_type",
        "conversation_markers",
        MARKER_SOURCE_TYPE_WITHOUT_GOAL_CHECK,
    )

    op.drop_index("idx_goal_events_source_event", table_name="goal_events")
    op.drop_index("uq_goal_events_goal_idempotency_key", table_name="goal_events")
    op.drop_index("idx_goal_events_conversation_created", table_name="goal_events")
    op.drop_index("uq_goal_events_goal_sequence", table_name="goal_events")
    op.drop_index("idx_goal_events_goal_sequence", table_name="goal_events")
    op.drop_table("goal_events")

    op.drop_index("idx_goal_continuations_workflow_run", table_name="goal_continuations")
    op.drop_index("uq_goal_continuations_goal_idempotency_key", table_name="goal_continuations")
    op.drop_index("uq_goal_continuations_one_active_per_goal_version", table_name="goal_continuations")
    op.drop_index("idx_goal_continuations_conversation_status", table_name="goal_continuations")
    op.drop_index("idx_goal_continuations_goal", table_name="goal_continuations")
    op.drop_table("goal_continuations")

    op.drop_index("uq_goal_criteria_goal_ordinal", table_name="goal_criteria")
    op.drop_index("idx_goal_criteria_goal", table_name="goal_criteria")
    op.drop_table("goal_criteria")

    op.drop_index("uq_goal_runs_one_open_per_conversation", table_name="goal_runs")
    op.drop_index("idx_goal_runs_status", table_name="goal_runs")
    op.drop_index("idx_goal_runs_conversation", table_name="goal_runs")
    op.drop_table("goal_runs")
