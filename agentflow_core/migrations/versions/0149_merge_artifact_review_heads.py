"""Merge database telemetry and artifact review marker migration heads.

Revision ID: 0149_merge_artifact_review_heads
Revises: 0148_database_query_telemetry, 0146_backfill_artifact_review_markers
Create Date: 2026-07-19
"""

from __future__ import annotations

revision = "0149_merge_artifact_review_heads"
down_revision = (
    "0148_database_query_telemetry",
    "0146_backfill_artifact_review_markers",
)
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
