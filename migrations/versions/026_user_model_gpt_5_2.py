"""Update user default model to GPT-5.2

Revision ID: 026_user_model_gpt_5_2
Revises: 025_default_model_gpt_5_2
Create Date: 2026-01-18

Updates user_settings.settings JSONB:
- model.selectedModel: openai/gpt-5.1 -> openai/gpt-5.2

This prevents persisted user settings from overriding the new tenant default.
"""

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "026_user_model_gpt_5_2"
down_revision = "025_default_model_gpt_5_2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    conn.execute(
        sa.text(
            """
            UPDATE user_settings
            SET settings = jsonb_set(
                settings,
                '{model,selectedModel}',
                '"openai/gpt-5.2"'::jsonb,
                true
            )
            WHERE settings->'model'->>'selectedModel' = 'openai/gpt-5.1'
            """
        )
    )


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(
        sa.text(
            """
            UPDATE user_settings
            SET settings = jsonb_set(
                settings,
                '{model,selectedModel}',
                '"openai/gpt-5.1"'::jsonb,
                true
            )
            WHERE settings->'model'->>'selectedModel' = 'openai/gpt-5.2'
            """
        )
    )

