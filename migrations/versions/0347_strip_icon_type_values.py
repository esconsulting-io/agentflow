"""Strip stored icon_type values from tool configurations and Agent Lab candidates.

Revision ID: 0347_strip_icon_type_values
Revises: 0346_budget_cap_intent
Create Date: 2026-11-16
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0347_strip_icon_type_values"
down_revision = "0346_budget_cap_intent"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            UPDATE tools
            SET configuration = configuration - 'icon_type'
            WHERE jsonb_typeof(configuration) = 'object'
              AND configuration ? 'icon_type'
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE conversations
            SET extra_metadata = jsonb_set(
                extra_metadata,
                '{agent_lab,candidates}',
                (
                    SELECT jsonb_agg(
                        CASE
                            WHEN jsonb_typeof(candidate) = 'object' THEN candidate - 'icon_type'
                            ELSE candidate
                        END
                        ORDER BY position
                    )
                    FROM jsonb_array_elements(extra_metadata #> '{agent_lab,candidates}')
                        WITH ORDINALITY AS candidates(candidate, position)
                )
            )
            WHERE origin_type = 'agent_lab'
              AND jsonb_typeof(extra_metadata #> '{agent_lab,candidates}') = 'array'
              AND EXISTS (
                  SELECT 1
                  FROM jsonb_array_elements(extra_metadata #> '{agent_lab,candidates}') AS candidates(candidate)
                  WHERE jsonb_typeof(candidate) = 'object'
                    AND candidate ? 'icon_type'
              )
            """
        )
    )


def downgrade() -> None:
    # Stripped values cannot be reconstructed; every build treats a missing icon_type as absent.
    pass
