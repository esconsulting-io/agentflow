"""Update backgroundModel default from gpt-5-nano to gpt-5.2 in user_settings.

Revision ID: 0009_bg_model_default
Revises: 0008_sched_wakeup_note
Create Date: 2026-03-10
"""

from alembic import op
import sqlalchemy as sa

revision = "0009_bg_model_default"
down_revision = "0008_sched_wakeup_note"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            UPDATE user_settings
            SET settings = jsonb_set(settings, '{model,backgroundModel}', '"openai/gpt-5.2"')
            WHERE settings #>> '{model,backgroundModel}' = 'openai/gpt-5-nano';
            """
        )
    )


def downgrade() -> None:
    op.execute(
        sa.text(
            """
            UPDATE user_settings
            SET settings = jsonb_set(settings, '{model,backgroundModel}', '"openai/gpt-5-nano"')
            WHERE settings #>> '{model,backgroundModel}' = 'openai/gpt-5.2';
            """
        )
    )
