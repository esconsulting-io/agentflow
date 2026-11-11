"""Add sub-agent relationship enablement.

Revision ID: 0082_agent_subagent_enablement
Revises: 0081_merge_0080_heads
Create Date: 2026-06-03
"""

from __future__ import annotations

from alembic import op

revision = "0082_agent_subagent_enablement"
down_revision = "0081_merge_0080_heads"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("ALTER TABLE agent_subagents ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT true")
    op.execute("ALTER TABLE agent_subagents ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP NOT NULL DEFAULT now()")
    op.execute("CREATE INDEX IF NOT EXISTS idx_agent_subagents_active ON agent_subagents (parent_id, is_active)")


def downgrade() -> None:
    raise RuntimeError(
        "Downgrade is not supported for agent_subagents enablement columns because they are part of the current "
        "baseline schema."
    )
