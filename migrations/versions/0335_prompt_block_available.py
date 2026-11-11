"""Prompt blocks carry one ``available`` switch.

The column and the ``previous`` revert payload both use the ``available`` key.
"""

from alembic import op

revision = "0335_prompt_block_available"
down_revision = "0334_teams_thread_indexes"
branch_labels = None
depends_on = None
backward_compatible = False


def _rename_previous_key(old: str, new: str) -> None:
    op.execute(
        f"UPDATE prompt_blocks SET previous = (previous - '{old}') || jsonb_build_object('{new}', previous -> '{old}') "
        f"WHERE previous IS NOT NULL AND previous ? '{old}'"
    )


def upgrade() -> None:
    op.drop_index("idx_prompt_blocks_enabled_active", table_name="prompt_blocks")
    op.alter_column("prompt_blocks", "enabled", new_column_name="available")
    op.create_index("idx_prompt_blocks_available_active", "prompt_blocks", ["available", "is_active"])
    _rename_previous_key("enabled", "available")


def downgrade() -> None:
    _rename_previous_key("available", "enabled")
    op.drop_index("idx_prompt_blocks_available_active", table_name="prompt_blocks")
    op.alter_column("prompt_blocks", "available", new_column_name="enabled")
    op.create_index("idx_prompt_blocks_enabled_active", "prompt_blocks", ["enabled", "is_active"])
