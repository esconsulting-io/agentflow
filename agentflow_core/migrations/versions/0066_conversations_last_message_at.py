"""Add conversations.last_message_at for user-visible activity tracking.

``conversations.updated_at`` bumps on every ``conversation_parts`` insert —
including tool calls, sub-agent invocations, and system events — so the SPA's
unread-dot comparison (``updated_at > last_read_at``) keeps reappearing on
chats the user has already read whenever a background agent run writes parts
behind the scenes.

``last_message_at`` is bumped only when a user-visible part lands (the user
message itself or the assistant's final-text reply). The SPA compares
``last_read_at`` against ``last_message_at`` instead, so the dot reacts to
real new messages and ignores tool/system churn. ``updated_at`` semantics
stay unchanged — sidebar sort + change detection keep using it.

Backfill: for each existing conversation, take MAX(started_at) over its
user-visible parts (user messages + top-level agent_text, filtered by the
same ``ui_hidden`` / ``hidden`` / ``injected`` rules as the runtime
predicate in ``framework/database/base.is_user_visible_part``). If a
conversation has no visible parts (zero-part conversations or chats that
only carry background activity), fall back to ``created_at``.

The naive ``COALESCE(updated_at, created_at)`` backfill would light up the
unread dot for every chat that had background activity since the user's
last read — exactly the bug this column exists to fix. The visible-part
MAX is conservative: it never bumps past the timestamp of an actual
user-visible row.
"""

from alembic import op
import sqlalchemy as sa

revision = "0066_conversations_last_message_at"
down_revision = "0065_conversation_source_dedup_index"
branch_labels = None
depends_on = None
backward_compatible = False


_BACKFILL_SQL = """
UPDATE conversations c
SET last_message_at = COALESCE(
    (
        SELECT MAX(p.started_at)
        FROM conversation_parts p
        WHERE p.conversation_id = c.id
          AND p.part_type IN ('user', 'agent_text')
          AND p.parent_call_id IS NULL
          -- Match the runtime ``is_user_visible_part`` decoder: TRIM + LOWER
          -- so 'True'/'TRUE'/' True '/' yes ' all resolve to the suppressor
          -- set {'true', '1', 'yes'}, then exclude those rows.
          AND COALESCE(LOWER(TRIM(p.extra_metadata->>'ui_hidden')), 'false') NOT IN ('true', '1', 'yes')
          AND COALESCE(LOWER(TRIM(p.extra_metadata->>'hidden')), 'false') NOT IN ('true', '1', 'yes')
          AND COALESCE(LOWER(TRIM(p.extra_metadata->>'injected')), 'false') NOT IN ('true', '1', 'yes')
    ),
    c.created_at
)
"""


def upgrade() -> None:
    op.add_column(
        "conversations",
        sa.Column("last_message_at", sa.DateTime(timezone=False), nullable=True),
    )
    op.execute(sa.text(_BACKFILL_SQL))


def downgrade() -> None:
    op.drop_column("conversations", "last_message_at")
