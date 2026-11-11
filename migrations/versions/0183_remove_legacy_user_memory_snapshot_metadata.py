"""Remove retired conversation-level user-memory snapshot metadata.

The live user-memory prompt now reads the memories table on each model call.
The old snapshot keys are no longer produced or consumed, so keeping them in
conversation metadata only exposes stale prompt material to metadata readers.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0183_remove_legacy_user_memory_snapshot_metadata"
down_revision = (
    "0182_move_about_user_into_current_user",
    "0182_llm_monthly_spend",
)
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(
        sa.text(
            """
            UPDATE conversations
            SET extra_metadata = (
                COALESCE(extra_metadata::jsonb, '{}'::jsonb)
                - 'user_memory_snapshot'
                - 'user_memory_snapshot_scope'
                - 'user_memory_snapshot_anchor_updated_at'
            )::json
            WHERE COALESCE(extra_metadata::jsonb, '{}'::jsonb) ?| ARRAY[
                'user_memory_snapshot',
                'user_memory_snapshot_scope',
                'user_memory_snapshot_anchor_updated_at'
            ]
            """
        )
    )


def downgrade() -> None:
    raise RuntimeError("0183_remove_legacy_user_memory_snapshot_metadata cannot be downgraded")
