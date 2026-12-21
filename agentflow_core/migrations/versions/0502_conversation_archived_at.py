"""Expand, DDL: ``conversations.archived_at`` becomes the conversation's lifecycle column (ES-1021, DATA-5).

A conversation was live while ``is_active``; its owner archived it with ``PATCH is_active=false`` and restored it with
``true`` (deleting a conversation is a hard delete). This revision adds ``archived_at timestamptz`` (NULL = live) and
its indexes; the next revision backfills it from the flag in batches and installs the trigger that keeps the two in
step for the previous release.

The three partial indexes on ``is_active`` (the list cursor, the partition cursor and the topic-eligibility index)
get ``archived_at IS NULL`` twins, built concurrently. The originals stay: the previous release still pages and
lists through them, and the contract revision drops them with ``is_active``. So does the migration-only
``idx_conversations_active_updated_at`` (``updated_at DESC WHERE is_active``), which gets no twin: the new live
cursor index leads with the same column. The plain ``is_active`` index is dropped; nothing filters on the boolean
alone.

Revision ID: 0502_conversation_archived_at
Revises: 0501_sandbox_mode_sugarbun
Create Date: 2026-12-10
"""

from __future__ import annotations

from alembic import op

from migrations.online_index_v1 import create_index_concurrently, drop_index_concurrently

revision = "0502_conversation_archived_at"
down_revision = "0501_sandbox_mode_sugarbun"
branch_labels = None
depends_on = None
backward_compatible = True

# Built by the upgrade, dropped by the downgrade: (name, CREATE statement).
_LIVE_INDEXES = (
    (
        "idx_conversations_live_cursor",
        "CREATE INDEX CONCURRENTLY idx_conversations_live_cursor ON conversations (updated_at DESC, id DESC) "
        "WHERE archived_at IS NULL",
    ),
    (
        "idx_conversations_live_partition_cursor",
        "CREATE INDEX CONCURRENTLY idx_conversations_live_partition_cursor "
        "ON conversations (scope_partition_key, updated_at DESC, id DESC) WHERE archived_at IS NULL",
    ),
    (
        "conversation_topic_live_eligible_idx",
        "CREATE INDEX CONCURRENTLY conversation_topic_live_eligible_idx ON conversations (last_message_at, id) "
        "WHERE archived_at IS NULL AND owner_user_id IS NOT NULL AND scope_partition_key IS NULL",
    ),
)
# Dropped by the upgrade, restored by the downgrade: (name, CREATE statement).
_LEGACY_INDEXES = (
    (
        "idx_conversations_is_active",
        "CREATE INDEX CONCURRENTLY idx_conversations_is_active ON conversations (is_active)",
    ),
)


def upgrade() -> None:
    op.execute("ALTER TABLE conversations ADD COLUMN IF NOT EXISTS archived_at timestamptz")
    for name, ddl in _LIVE_INDEXES:
        create_index_concurrently(name, ddl)
    for name, _ddl in _LEGACY_INDEXES:
        drop_index_concurrently(name)


def downgrade() -> None:
    for name, ddl in _LEGACY_INDEXES:
        create_index_concurrently(name, ddl)
    for name, _ddl in _LIVE_INDEXES:
        drop_index_concurrently(name)
    op.execute("ALTER TABLE conversations DROP COLUMN IF EXISTS archived_at")
