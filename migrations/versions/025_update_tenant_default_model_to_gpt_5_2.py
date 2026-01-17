"""Update tenant default model to GPT-5.2

Revision ID: 025_update_tenant_default_model_to_gpt_5_2
Revises: 024_fix_emails_agent_gmail_icon
Create Date: 2026-01-13

Updates tenant_settings.settings JSONB:
- model.selectedModel: openai/gpt-5.1 -> openai/gpt-5.2

Does NOT modify user_settings.
"""

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "025_update_tenant_default_model_to_gpt_5_2"
down_revision = "024_fix_emails_agent_gmail_icon"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    conn.execute(
        sa.text(
            """
            UPDATE tenant_settings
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
            UPDATE tenant_settings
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

