"""Remove the retired server-detected timezone user setting.

Revision ID: 0239_remove_retired_detected_timezone
Revises: 0238_agent_lab_candidate_response_contract
"""

from __future__ import annotations

from alembic import op

revision = "0239_remove_retired_detected_timezone"
down_revision = "0238_agent_lab_candidate_response_contract"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE user_settings
        SET settings = settings #- '{personalization,detectedTimezone}'
        WHERE jsonb_typeof(settings->'personalization') = 'object'
          AND (settings->'personalization') ? 'detectedTimezone'
        """
    )


def downgrade() -> None:
    # The removed value was derived from a prior request and cannot be
    # reconstructed safely.
    pass
