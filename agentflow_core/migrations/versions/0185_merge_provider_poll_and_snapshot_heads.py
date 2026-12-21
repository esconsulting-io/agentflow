"""Merge the provider-poll and request-snapshot migration heads.

Revision ID: 0185_merge_provider_poll_and_snapshot_heads
Revises: 0183_provider_batch_poll_fencing, 0184_llm_snapshot_history_scope
"""

from __future__ import annotations

revision = "0185_merge_provider_poll_and_snapshot_heads"
down_revision = ("0183_provider_batch_poll_fencing", "0184_llm_snapshot_history_scope")
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
