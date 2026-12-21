"""Merge the guardrail-instance and current core migration heads.

Revision ID: 0186_merge_guardrail_and_snapshot_heads
Revises: 0178_agent_guardrail_instances, 0185_merge_provider_poll_and_snapshot_heads
"""

from __future__ import annotations

revision = "0186_merge_guardrail_and_snapshot_heads"
down_revision = ("0178_agent_guardrail_instances", "0185_merge_provider_poll_and_snapshot_heads")
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
