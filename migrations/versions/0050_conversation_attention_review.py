"""Add needs_review conversation markers and artifact review metadata.

Revision ID: 0050_conversation_attention_review
Revises: 0049_remove_enable_retrieval_user_setting
Create Date: 2026-05-02
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0050_conversation_attention_review"
down_revision = "0049_remove_enable_retrieval_user_setting"
branch_labels = None
depends_on = None
backward_compatible = False

_OLD_MARKER_KIND_CHECK = (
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
    ")"
)

_NEW_MARKER_KIND_CHECK = (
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
    "'needs_review', "
    "'blocked', "
    "'scheduled', "
    "'failed', "
    "'cancelled', "
    "'in_progress', "
    "'complete'"
    ")"
)


def upgrade() -> None:
    op.add_column(
        "artifacts",
        sa.Column("requires_review", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column(
        "artifacts",
        sa.Column(
            "review_resolves_on",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )

    op.execute(
        """
        UPDATE artifacts
        SET requires_review = true, review_resolves_on = '["sent"]'::jsonb
        WHERE name = 'draft_email'
        """
    )
    op.execute(
        """
        UPDATE artifacts
        SET requires_review = true, review_resolves_on = '["sent", "scheduled"]'::jsonb
        WHERE name = 'draft_slack_message'
        """
    )
    op.execute(
        """
        UPDATE artifacts
        SET requires_review = true, review_resolves_on = '["scheduled"]'::jsonb
        WHERE name = 'draft_meeting_invite'
        """
    )
    op.execute(
        """
        UPDATE artifacts
        SET requires_review = true, review_resolves_on = '["created"]'::jsonb
        WHERE name = 'draft_task'
        """
    )
    op.execute(
        """
        UPDATE artifacts
        SET requires_review = true, review_resolves_on = '["scheduled", "deleted"]'::jsonb
        WHERE name = 'draft_scheduled_task'
        """
    )

    op.drop_constraint("check_conversation_marker_kind", "conversation_markers", type_="check")
    op.create_check_constraint(
        "check_conversation_marker_kind",
        "conversation_markers",
        _NEW_MARKER_KIND_CHECK,
    )


def downgrade() -> None:
    op.execute("DELETE FROM conversation_markers WHERE kind = 'needs_review'")
    op.drop_constraint("check_conversation_marker_kind", "conversation_markers", type_="check")
    op.create_check_constraint(
        "check_conversation_marker_kind",
        "conversation_markers",
        _OLD_MARKER_KIND_CHECK,
    )
    op.drop_column("artifacts", "review_resolves_on")
    op.drop_column("artifacts", "requires_review")
