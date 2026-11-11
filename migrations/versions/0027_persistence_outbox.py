"""Add persistence_outbox table for durable streaming-write retries.

Three hot-path writes (tool completion rows, pre-tool assistant text, and
pre-tool reasoning) are dispatched via ``fire_and_forget`` today. They
drain on graceful shutdown, but OOM / SIGKILL / ALB-timeout during a
rolling deploy can drop them — leaving conversations with an in-memory
"tool finished" view alongside a persistent "tool still running" row, or
streamed text the user saw that never landed in ``conversation_parts``.

The outbox persists the intent to write synchronously, then a background
reconciler applies handlers and deletes rows on success. If the process
dies before the apply completes, the row survives and a later tick
retries it with exponential backoff.

Revision ID: 0027_persistence_outbox
Revises: 0026_kb_embedding_dim_column
Create Date: 2026-04-22
"""

from alembic import op
import sqlalchemy as sa

revision = "0027_persistence_outbox"
down_revision = "0026_kb_embedding_dim_column"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(sa.text("CREATE EXTENSION IF NOT EXISTS pgcrypto;"))
    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS persistence_outbox (
                id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                handler TEXT NOT NULL,
                payload JSONB NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                next_retry_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """
        )
    )
    # Partial index keyed to ``next_retry_at`` so the worker's "claim
    # ready rows" query is a cheap index scan even when the table
    # accumulates under load.
    op.execute(
        sa.text("CREATE INDEX IF NOT EXISTS idx_persistence_outbox_next_retry ON persistence_outbox (next_retry_at);")
    )


def downgrade() -> None:
    op.execute(sa.text("DROP INDEX IF EXISTS idx_persistence_outbox_next_retry;"))
    op.execute(sa.text("DROP TABLE IF EXISTS persistence_outbox;"))
