"""Merge artifact review and prompt-chip icon migration heads.

Revision ID: 0150_merge_prompt_chip_icon_heads
Revises: 0149_merge_artifact_review_heads, 0147_prompt_chip_icons
Create Date: 2026-07-19
"""

from __future__ import annotations

revision = "0150_merge_prompt_chip_icon_heads"
down_revision = (
    "0149_merge_artifact_review_heads",
    "0147_prompt_chip_icons",
)
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
