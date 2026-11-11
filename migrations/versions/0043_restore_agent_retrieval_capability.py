"""Restore ``agents.enable_retrieval`` as an opt-in capability flag.

Revision ID: 0043_restore_agent_retrieval_capability
Revises: 0042_repair_kb_enrichment_completed_at
Create Date: 2026-04-28
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0043_restore_agent_retrieval_capability"
down_revision = "0042_repair_kb_enrichment_completed_at"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    # Keep the server-side default permanently so raw SQL inserts that don't
    # explicitly set the column (e.g. the tenant-isolation test fixtures'
    # `INSERT INTO agents (id, name, is_system_agent, is_active) VALUES
    # (...)`) don't trip the NOT NULL constraint. The SQLAlchemy model has
    # `default=False` for ORM-level inserts; the server_default covers every
    # other path (other migrations, ad-hoc SQL, replication backfills).
    op.add_column(
        "agents",
        sa.Column("enable_retrieval", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.create_index("idx_agents_enable_retrieval", "agents", ["enable_retrieval"])


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_agents_enable_retrieval")
    op.execute("ALTER TABLE agents DROP COLUMN IF EXISTS enable_retrieval")
