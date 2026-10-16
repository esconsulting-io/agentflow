"""Raise the default agent turn budget from 10 to 20.

``agents.max_turns`` is persisted per agent, so changing ``DEFAULT_MAX_TURNS`` alone leaves every existing agent at the
old default. Rows still at exactly 10 carry the old default and move to 20; any other value was chosen explicitly and
is kept. Downgrade moves rows at 20 back to 10, so an agent explicitly set to 20 before this revision also returns to
10.

Revision ID: 0249_default_max_turns_20
Revises: 0247_conversation_scoped_execution_part_ids
Create Date: 2026-09-28
"""

from __future__ import annotations

from alembic import op

revision = "0249_default_max_turns_20"
down_revision = "0247_conversation_scoped_execution_part_ids"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE agents ALTER COLUMN max_turns SET DEFAULT 20")
    op.execute("UPDATE agents SET max_turns = 20 WHERE max_turns = 10")


def downgrade() -> None:
    op.execute("UPDATE agents SET max_turns = 10 WHERE max_turns = 20")
    op.execute("ALTER TABLE agents ALTER COLUMN max_turns SET DEFAULT 10")
