"""Add icons to persisted prompt chip overrides.

Revision ID: 0147_prompt_chip_icons
Revises: 0146_agent_prompt_chips
"""

from alembic import op

revision = "0147_prompt_chip_icons"
down_revision = "0146_agent_prompt_chips"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(
        """
        UPDATE agents
        SET prompt_chips = NULL
        WHERE prompt_chips = 'null'::jsonb
        """
    )
    op.execute(
        """
        UPDATE agents
        SET prompt_chips = (
            SELECT jsonb_agg(
                chip.value || '{"icon": "chat"}'::jsonb ORDER BY chip.ordinality
            )
            FROM jsonb_array_elements(prompt_chips) WITH ORDINALITY AS chip(value, ordinality)
        )
        WHERE prompt_chips IS NOT NULL
          AND jsonb_array_length(prompt_chips) > 0
        """
    )


def downgrade() -> None:
    op.execute(
        """
        UPDATE agents
        SET prompt_chips = (
            SELECT jsonb_agg(chip.value - 'icon' ORDER BY chip.ordinality)
            FROM jsonb_array_elements(prompt_chips) WITH ORDINALITY AS chip(value, ordinality)
        )
        WHERE prompt_chips IS NOT NULL
          AND jsonb_array_length(prompt_chips) > 0
        """
    )
