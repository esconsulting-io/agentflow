"""Merge dual 0036 heads (memory_blocks_subject_type_check + kb_enrichment_completed_at).

Two PRs (#463 memory scoping, #460 KB enrichment lifecycle) each added a
0036 migration off 0035 and landed near-simultaneously, leaving the chain
with two heads. ``alembic upgrade head`` then errors out because it can't
pick one. This migration is a pure no-op merge — it ties both heads together
without touching schema or data.

Revision ID: 0038_merge_0036_heads
Revises: 0036_memory_blocks_subject_type_check, 0037_kb_timestamps_timezone_aware
Create Date: 2026-04-26
"""

from __future__ import annotations

revision = "0038_merge_0036_heads"
down_revision = ("0036_memory_blocks_subject_type_check", "0037_kb_timestamps_timezone_aware")
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
