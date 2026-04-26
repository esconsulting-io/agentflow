"""Add origin/source tracking + read-state columns to conversations.

Promotes four signals out of ``conversations.extra_metadata`` JSON into
typed columns so the SPA can filter, index, and back-link conversations
by where they were started:

- ``source`` — free-form string (no enum yet; the source vocabulary is
  still settling and the SPA author needs flexibility to pass any value)
- ``source_id`` — opaque external identifier; meaning is per-source
- ``source_metadata`` — JSONB for source-specific extras (recording URL,
  permalink, journey labels, etc.)
- ``last_read_at`` — read-state for the "🔵 New" affordance

Backfills existing rows from ``extra_metadata`` so the new columns are
populated for the conversations that already carry origin signals
(playground / journey / etc.). The original keys are NOT removed from
``extra_metadata`` — the codebase is pre-prod but writers + the SPA
work-in-progress still rely on the JSON path; we'll clean that up in
a follow-up once the column-side contract has settled.

Revision ID: 0034_conversation_origin_columns
Revises: 0033_assistant_message_stream_states
Create Date: 2026-04-26
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0034_conversation_origin_columns"
down_revision = "0033_assistant_message_stream_states"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "conversations",
        sa.Column("source", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "conversations",
        sa.Column("source_id", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "conversations",
        sa.Column("source_metadata", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.add_column(
        "conversations",
        sa.Column("last_read_at", sa.DateTime(), nullable=True),
    )

    # Backfill from existing extra_metadata. The two known writers today
    # (POST /agent/{id}/chat and POST /internal/journey/chat) tag rows
    # with ``source`` strings; the journey path also stores a structured
    # ``source_ref`` object whose ``instance_uuid`` is the most stable
    # identifier for the journey execution. Use the JSONB ``->>`` text
    # accessor so non-string values fall through to NULL rather than
    # explode the migration.
    op.execute(
        """
        UPDATE conversations
        SET source = extra_metadata->>'source'
        WHERE source IS NULL
          AND extra_metadata IS NOT NULL
          AND extra_metadata->>'source' IS NOT NULL
        """
    )
    op.execute(
        """
        UPDATE conversations
        SET source_id = extra_metadata->'source_ref'->>'instance_uuid'
        WHERE source_id IS NULL
          AND extra_metadata IS NOT NULL
          AND extra_metadata->'source_ref'->>'instance_uuid' IS NOT NULL
        """
    )

    # Indexes — keep these minimal. ``source`` filters are already used
    # by ``list_conversations``; the composite (source, source_id) index
    # supports the planned "fetch by origin" lookup the SPA sidebar will
    # call. Partial unread index keeps the badge query cheap on active
    # rows. No unique constraint yet — the SPA author wants flexibility
    # while the source vocabulary settles.
    op.create_index("idx_conversations_source", "conversations", ["source"])
    op.create_index(
        "idx_conversations_source_lookup",
        "conversations",
        ["source", "source_id"],
        postgresql_where=sa.text("source_id IS NOT NULL"),
    )
    op.create_index(
        "idx_conversations_user_unread",
        "conversations",
        ["user_id", "last_read_at"],
        postgresql_where=sa.text("is_active = true"),
    )


def downgrade() -> None:
    op.drop_index("idx_conversations_user_unread", table_name="conversations")
    op.drop_index("idx_conversations_source_lookup", table_name="conversations")
    op.drop_index("idx_conversations_source", table_name="conversations")
    op.drop_column("conversations", "last_read_at")
    op.drop_column("conversations", "source_metadata")
    op.drop_column("conversations", "source_id")
    op.drop_column("conversations", "source")
