"""Merge reasoning part-type migration with dev migration head.

Revision ID: 0039_merge_reasoning_with_dev_heads
Revises: 0036_agent_text_reasoning_part_types, 0038_merge_0036_heads
Create Date: 2026-04-26 15:18:00.000000
"""

from __future__ import annotations

revision = "0039_merge_reasoning_with_dev_heads"
down_revision = (
    "0036_agent_text_reasoning_part_types",
    "0038_merge_0036_heads",
)
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
