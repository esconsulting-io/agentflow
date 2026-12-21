"""Convert ``knowledge_bases.created_at`` / ``updated_at`` to ``TIMESTAMPTZ``.

The new ``enrichment_completed_at`` column (added in 0036) was introduced
as ``DateTime(timezone=True)`` to follow modern best practice. ``created_at``
and ``updated_at`` on the same table were the older naive ``DateTime``
shape — mixing on a single row trips application code that compares
timezone-aware against naive datetimes (``TypeError``).

Postgres stores both ``TIMESTAMP`` and ``TIMESTAMPTZ`` as 8-byte UTC
internally; the ALTER ... TYPE statement is a metadata-only change with
``USING <col> AT TIME ZONE 'UTC'`` to interpret existing naive values as
UTC. No data movement, no rewrite.

Revision ID: 0037_kb_timestamps_timezone_aware
Revises: 0036_kb_enrichment_completed_at
Create Date: 2026-04-26
"""

from __future__ import annotations

from alembic import op

revision = "0037_kb_timestamps_timezone_aware"
down_revision = "0036_kb_enrichment_completed_at"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(
        "ALTER TABLE knowledge_bases ALTER COLUMN created_at TYPE TIMESTAMPTZ USING created_at AT TIME ZONE 'UTC'"
    )
    op.execute(
        "ALTER TABLE knowledge_bases ALTER COLUMN updated_at TYPE TIMESTAMPTZ USING updated_at AT TIME ZONE 'UTC'"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE knowledge_bases ALTER COLUMN created_at TYPE TIMESTAMP USING created_at AT TIME ZONE 'UTC'")
    op.execute("ALTER TABLE knowledge_bases ALTER COLUMN updated_at TYPE TIMESTAMP USING updated_at AT TIME ZONE 'UTC'")
