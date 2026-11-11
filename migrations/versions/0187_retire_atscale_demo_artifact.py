"""Retire the removed AtScale demo artifact catalog entry.

Revision ID: 0187_retire_atscale_demo_artifact
Revises: 0186_merge_guardrail_and_snapshot_heads
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0187_retire_atscale_demo_artifact"
down_revision = "0186_merge_guardrail_and_snapshot_heads"
branch_labels = None
depends_on = None
backward_compatible = False

_ARTIFACT_ID = "720f7f0c-7f8e-529a-88b2-74654fa25deb"
_ARTIFACT_NAME = "atscale_cube_overview"


def upgrade() -> None:
    bind = op.get_bind()
    rows = (
        bind.execute(
            sa.text(
                "SELECT id::text, name, created_by_user_id FROM artifacts "
                "WHERE id = CAST(:artifact_id AS uuid) OR name = :artifact_name ORDER BY id"
            ),
            {"artifact_id": _ARTIFACT_ID, "artifact_name": _ARTIFACT_NAME},
        )
        .mappings()
        .all()
    )
    if not rows:
        return
    if len(rows) != 1 or rows[0]["id"] != _ARTIFACT_ID or rows[0]["name"] != _ARTIFACT_NAME:
        raise RuntimeError("Cannot retire AtScale demo artifact: its deterministic ID or name is owned by another row")
    if rows[0]["created_by_user_id"] is not None:
        raise RuntimeError("Cannot retire AtScale demo artifact: the catalog row is user-owned")

    bind.execute(
        sa.text(
            "UPDATE agent_artifacts SET is_active = false, updated_at = NOW() "
            "WHERE artifact_id = CAST(:artifact_id AS uuid) AND is_active = true"
        ),
        {"artifact_id": _ARTIFACT_ID},
    )
    bind.execute(
        sa.text(
            "UPDATE artifacts SET available = false, is_active = false, updated_at = NOW() "
            "WHERE id = CAST(:artifact_id AS uuid) AND name = :artifact_name"
        ),
        {"artifact_id": _ARTIFACT_ID, "artifact_name": _ARTIFACT_NAME},
    )


def downgrade() -> None:
    raise RuntimeError(
        "0187_retire_atscale_demo_artifact cannot restore a catalog entry whose source definition was removed"
    )
