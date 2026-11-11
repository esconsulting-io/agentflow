"""Remove retired personalization and planning user settings.

Revision ID: 0151_remove_retired_user_settings
Revises: 0150_merge_prompt_chip_icon_heads
Create Date: 2026-07-20
"""

from __future__ import annotations

from alembic import op

revision = "0151_remove_retired_user_settings"
down_revision = "0150_merge_prompt_chip_icon_heads"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(
        """
        UPDATE user_settings
        SET settings = settings
            #- '{personalization,voice}'
            #- '{personalization,style}'
            #- '{personalization,verbosity}'
            #- '{personalization,customInstructions}'
            #- '{personalization,baseStyleTone}'
            #- '{capabilities,enablePlanning}'
        WHERE (settings #> '{personalization}') ?| ARRAY[
            'voice',
            'style',
            'verbosity',
            'customInstructions',
            'baseStyleTone'
        ]
        OR (settings #> '{capabilities}') ? 'enablePlanning'
        """
    )


def downgrade() -> None:
    # Deleted user choices cannot be reconstructed without inventing values.
    pass
