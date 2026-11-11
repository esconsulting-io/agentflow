"""Merge the A2MDX artifact-definition migration with the current main head."""

from __future__ import annotations

revision = "0181_merge_artifact_mdx_head"
down_revision = ("0154_artifacts_mdx_definition", "0180_snapshot_rebuild_hash_matched_at_capture")
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
