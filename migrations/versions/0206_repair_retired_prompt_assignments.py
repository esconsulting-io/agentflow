"""Remove framework prompt blocks retired before tenant snapshots were repaired.

Revision ID: 0206_repair_retired_prompt_assignments
Revises: 0205_rename_agent_lab_targets_to_candidates
Create Date: 2026-08-23
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY

revision = "0206_repair_retired_prompt_assignments"
down_revision = "0205_rename_agent_lab_targets_to_candidates"
branch_labels = None
depends_on = None
backward_compatible = False

# These legacy CRM block identifiers were removed from both the framework and
# the customer extension before tenant snapshots were repaired. They are not
# tenant-authored prompt text. Keep this list explicit so a future retired
# block cannot be removed from authored configurations accidentally.
_RETIRED_FRAMEWORK_BLOCK_IDS = (
    "crm_fiscal_quarters",
    "crm_mappings",
    "crm_rep_hierarchy",
    "crm_user_summary",
)


def upgrade() -> None:
    retired_ids = sa.bindparam(
        "retired_ids",
        value=list(_RETIRED_FRAMEWORK_BLOCK_IDS),
        type_=ARRAY(sa.Text()),
    )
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
                    WHERE selected.block_id <> ALL(:retired_ids)
                ),
                revision = revision + 1,
                updated_at = NOW()
            WHERE config.block_ids IS NOT NULL
              AND config.block_ids ?| :retired_ids
            """
        ).bindparams(retired_ids)
    )


def downgrade() -> None:
    # The retired registrations no longer exist, so restoring their selections
    # would make prompt assembly fail closed again.
    pass
