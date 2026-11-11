"""Move About You rendering into the direct-only current_user context.

Revision ID: 0182_move_about_user_into_current_user
Revises: 0181_merge_artifact_mdx_head
"""

from __future__ import annotations

from typing import Any, Mapping

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0182_move_about_user_into_current_user"
down_revision = "0181_merge_artifact_mdx_head"
branch_labels = None
depends_on = None
backward_compatible = False

_ABOUT_USER = "about_user"


def _without_about_user(config: Mapping[str, Any]) -> list[str] | None:
    block_ids = config["block_ids"]
    if not isinstance(block_ids, list) or not all(isinstance(block_id, str) for block_id in block_ids):
        raise RuntimeError(f"Malformed prompt config {config['id']}: block_ids must be a string array")
    next_ids = [block_id for block_id in block_ids if block_id != _ABOUT_USER]
    return next_ids if next_ids != block_ids else None


def upgrade() -> None:
    bind = op.get_bind()
    configs = bind.execute(sa.text("SELECT id, block_ids FROM prompt_configs ORDER BY id")).mappings().all()
    for config in configs:
        block_ids = _without_about_user(config)
        if block_ids is None:
            continue
        bind.execute(
            sa.text(
                "UPDATE prompt_configs SET block_ids = :block_ids, revision = revision + 1, updated_at = NOW() "
                "WHERE id = :id"
            ).bindparams(sa.bindparam("block_ids", type_=JSONB)),
            {"id": config["id"], "block_ids": block_ids},
        )

    # ``about_user`` is now a reserved tag inside the direct-only current_user
    # block, so no active prompt block may continue to render under that name.
    # Disable rather than delete agent-owned rows so tenant-authored content is
    # recoverable even though its retired prompt selection is no longer valid.
    bind.execute(
        sa.text(
            "UPDATE prompt_blocks SET is_active = false, enabled = false, revision = revision + 1, "
            "updated_at = NOW() WHERE is_active IS TRUE "
            "AND block_type = 'dynamic' AND name = :name"
        ),
        {"name": _ABOUT_USER},
    )


def downgrade() -> None:
    raise RuntimeError(
        "0182_move_about_user_into_current_user cannot be downgraded without restoring prompt assignments"
    )
