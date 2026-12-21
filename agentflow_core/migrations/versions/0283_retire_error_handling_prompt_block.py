"""Remove the retired error_handling prompt block from tenant prompt configurations.

Revision ID: 0283_retire_error_handling_prompt_block
Revises: 0282_kb_processing_status
Create Date: 2026-10-25
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0283_retire_error_handling_prompt_block"
down_revision = "0282_kb_processing_status"
branch_labels = None
depends_on = None
backward_compatible = False

# The framework error_handling block was folded into execution_protocol and its
# registration removed. Agent-owned rows with this name are framework snapshots
# materialized from that registration, not tenant-authored shared blocks.
_RETIRED_FRAMEWORK_BLOCK_ID = "error_handling"


def upgrade() -> None:
    retired_id = sa.bindparam("retired_id", value=_RETIRED_FRAMEWORK_BLOCK_ID, type_=sa.Text())
    op.execute(
        sa.text(
            """
            UPDATE prompt_configs AS config
            SET block_ids = (
                    SELECT COALESCE(
                        jsonb_agg(selected.block_id ORDER BY selected.ordinality),
                        '[]'::jsonb
                    )
                    FROM jsonb_array_elements_text(config.block_ids)
                        WITH ORDINALITY AS selected(block_id, ordinality)
                    WHERE selected.block_id <> :retired_id
                ),
                revision = revision + 1,
                updated_at = NOW()
            WHERE config.block_ids IS NOT NULL
              AND config.block_ids ? :retired_id
            """
        ).bindparams(retired_id)
    )
    op.execute(
        sa.text(
            """
            DELETE FROM prompt_blocks
            WHERE name = :retired_id
              AND owner_agent_id IS NOT NULL
            """
        ).bindparams(retired_id)
    )


def downgrade() -> None:
    # The retired registration no longer exists, so restoring its selections
    # would make prompt assembly fail closed again.
    pass
