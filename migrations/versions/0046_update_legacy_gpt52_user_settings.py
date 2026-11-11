"""Update legacy GPT-5.2 user setting model IDs.

Revision ID: 0046_legacy_gpt52_settings
Revises: 0045_batch_job_idempotency_index
Create Date: 2026-05-02
"""

from alembic import op
import sqlalchemy as sa

revision = "0046_legacy_gpt52_settings"
down_revision = "0045_batch_job_idempotency_index"
branch_labels = None
depends_on = None
backward_compatible = False


def _replace_model_setting(path: str, replacement: str) -> None:
    op.execute(
        sa.text(
            f"""
            UPDATE user_settings
            SET settings = jsonb_set(settings, '{{model,{path}}}', CAST(:replacement AS jsonb), false)
            WHERE settings #>> '{{model,{path}}}' = 'openai/gpt-5.2';
            """
        ).bindparams(replacement=f'"{replacement}"')
    )


def upgrade() -> None:
    _replace_model_setting("selectedModel", "openai/gpt-5.4")
    _replace_model_setting("backgroundModel", "openai/gpt-5.4-mini")
    _replace_model_setting("subAgentModel", "openai/gpt-5.4-mini")


def downgrade() -> None:
    # Intentional no-op: user_settings are mutable preferences, so after this
    # migration runs we cannot distinguish migrated GPT-5.2 values from
    # legitimate user-selected GPT-5.4/5.4-mini values. Reverting every matching
    # setting on rollback would corrupt newer choices.
    pass
