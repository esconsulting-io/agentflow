"""Retire unreferenced blocks imported from legacy prompt fields.

Revision ID: 0174_retire_legacy_prompt_blocks
Revises: 0173_data_provenance_prompt_block
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0174_retire_legacy_prompt_blocks"
down_revision = "0173_data_provenance_prompt_block"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    reference = (
        bind.execute(
            sa.text(
                "SELECT config.id, block.value AS block_id FROM prompt_configs AS config "
                "CROSS JOIN LATERAL jsonb_array_elements_text(config.block_ids) AS block(value) "
                "WHERE block.value IN ('legacy_system_prompt', 'legacy_custom_instructions') "
                "ORDER BY config.id, block.value LIMIT 1"
            )
        )
        .mappings()
        .first()
    )
    if reference:
        raise RuntimeError(
            f"Cannot retire legacy prompt blocks: prompt config {reference['id']} still references "
            f"{reference['block_id']}. Move that content into a current prompt block before migrating."
        )
    bind.execute(
        sa.text(
            "UPDATE prompt_blocks SET is_active = false, enabled = false, revision = revision + 1, "
            "updated_at = NOW() WHERE is_active = true AND name IN "
            "('legacy_system_prompt', 'legacy_custom_instructions')"
        )
    )


def downgrade() -> None:
    raise RuntimeError("0174_retire_legacy_prompt_blocks cannot be downgraded without restoring retired prompt data")
