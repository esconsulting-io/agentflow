"""Merge 0080 migration heads.

Revision ID: 0081_merge_0080_heads
Revises: 0080_drop_byo_default_models, 0080_merge_artifact_0079_heads
Create Date: 2026-06-02
"""

from __future__ import annotations

revision = "0081_merge_0080_heads"
down_revision = (
    "0080_drop_byo_default_models",
    "0080_merge_artifact_0079_heads",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
