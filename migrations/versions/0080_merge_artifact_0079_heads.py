"""Merge artifact migration heads.

Revision ID: 0080_merge_artifact_0079_heads
Revises: 0079_normalize_scheduled_task_artifact_state, 0079_retire_jedi_council_artifact
Create Date: 2026-06-01
"""

revision = "0080_merge_artifact_0079_heads"
down_revision = (
    "0079_normalize_scheduled_task_artifact_state",
    "0079_retire_jedi_council_artifact",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
