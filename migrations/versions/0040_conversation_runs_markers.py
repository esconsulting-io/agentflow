"""Add conversation runs and markers.

Separates the conversation thread from execution lifecycle and inbox/action
state:

- ``conversation_runs`` tracks each root agent execution for a conversation.
- ``conversation_markers`` stores filterable UI/inbox markers such as read
  cursors, pinned/archive/snooze state, action-required flags, and status tags.

Revision ID: 0040_conversation_runs_markers
Revises: 0039_merge_reasoning_with_dev_heads
Create Date: 2026-04-26
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0040_conversation_runs_markers"
down_revision = "0039_merge_reasoning_with_dev_heads"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "conversation_runs",
        sa.Column("id", sa.String(length=255), nullable=False),
        sa.Column("conversation_id", sa.String(length=255), nullable=False),
        sa.Column("message_id", sa.String(length=255), nullable=True),
        sa.Column("root_call_id", sa.String(length=255), nullable=True),
        sa.Column("user_id", sa.String(length=255), nullable=True),
        sa.Column("status", sa.String(length=50), nullable=False, server_default="running"),
        sa.Column("started_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
        sa.Column("last_heartbeat_at", sa.DateTime(), nullable=True),
        sa.Column("error_info", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "extra_metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'waiting_for_user', 'completed', 'failed', 'cancelled')",
            name="check_conversation_run_status",
        ),
        sa.ForeignKeyConstraint(["conversation_id"], ["conversations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "idx_conversation_runs_conversation_status",
        "conversation_runs",
        ["conversation_id", "status"],
    )
    op.create_index("idx_conversation_runs_user_status", "conversation_runs", ["user_id", "status"])
    op.create_index("idx_conversation_runs_updated_at", "conversation_runs", ["updated_at"])
    op.create_index(
        "uq_conversation_runs_root_call_id",
        "conversation_runs",
        ["root_call_id"],
        unique=True,
        postgresql_where=sa.text("root_call_id IS NOT NULL"),
    )

    op.create_table(
        "conversation_markers",
        sa.Column("id", sa.String(length=255), nullable=False),
        sa.Column("conversation_id", sa.String(length=255), nullable=False),
        sa.Column("user_id", sa.String(length=255), nullable=True),
        sa.Column("kind", sa.String(length=64), nullable=False),
        sa.Column("state", sa.String(length=32), nullable=False, server_default="active"),
        sa.Column("source_type", sa.String(length=64), nullable=True),
        sa.Column("source_id", sa.String(length=255), nullable=True),
        sa.Column("severity", sa.String(length=32), nullable=True),
        sa.Column(
            "value",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")),
        sa.Column("resolved_at", sa.DateTime(), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.CheckConstraint(
            "kind IN ("
            "'read_cursor', "
            "'pinned', "
            "'archived', "
            "'muted', "
            "'snoozed', "
            "'dismissed', "
            "'notification_level', "
            "'needs_reply', "
            "'needs_approval', "
            "'blocked', "
            "'scheduled', "
            "'failed', "
            "'cancelled', "
            "'in_progress', "
            "'complete'"
            ")",
            name="check_conversation_marker_kind",
        ),
        sa.CheckConstraint("state IN ('active', 'resolved')", name="check_conversation_marker_state"),
        sa.CheckConstraint(
            "severity IS NULL OR severity IN ('info', 'warning', 'error')",
            name="check_conversation_marker_severity",
        ),
        sa.ForeignKeyConstraint(["conversation_id"], ["conversations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "idx_conversation_markers_conversation_kind_state",
        "conversation_markers",
        ["conversation_id", "kind", "state"],
    )
    op.create_index(
        "idx_conversation_markers_user_kind_state",
        "conversation_markers",
        ["user_id", "kind", "state"],
    )
    op.create_index(
        "idx_conversation_markers_source",
        "conversation_markers",
        ["source_type", "source_id"],
        postgresql_where=sa.text("source_id IS NOT NULL"),
    )
    op.create_index(
        "idx_conversation_markers_active_conversation",
        "conversation_markers",
        ["conversation_id", "updated_at"],
        postgresql_where=sa.text("state = 'active'"),
    )
    op.create_index(
        "idx_conversation_markers_expires_at",
        "conversation_markers",
        ["expires_at"],
        postgresql_where=sa.text("expires_at IS NOT NULL AND state = 'active'"),
    )


def downgrade() -> None:
    op.drop_index("idx_conversation_markers_expires_at", table_name="conversation_markers")
    op.drop_index("idx_conversation_markers_active_conversation", table_name="conversation_markers")
    op.drop_index("idx_conversation_markers_source", table_name="conversation_markers")
    op.drop_index("idx_conversation_markers_user_kind_state", table_name="conversation_markers")
    op.drop_index("idx_conversation_markers_conversation_kind_state", table_name="conversation_markers")
    op.drop_table("conversation_markers")

    op.drop_index("uq_conversation_runs_root_call_id", table_name="conversation_runs")
    op.drop_index("idx_conversation_runs_updated_at", table_name="conversation_runs")
    op.drop_index("idx_conversation_runs_user_status", table_name="conversation_runs")
    op.drop_index("idx_conversation_runs_conversation_status", table_name="conversation_runs")
    op.drop_table("conversation_runs")
