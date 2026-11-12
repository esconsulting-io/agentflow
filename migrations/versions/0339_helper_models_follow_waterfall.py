"""The helper assignment column defaults to no explicit assignments.

Revision ID: 0339_helper_models_follow_waterfall
Revises: 0338_async_job_prompt_block_definitions

A helper without an entry in ``tenant_config.llm_helper_models`` runs on the model waterfall (tenant Default model,
then the cheapest enabled capable model). Stored assignments are unchanged.
"""

from alembic import op
import sqlalchemy as sa

revision = "0339_helper_models_follow_waterfall"
down_revision = "0338_async_job_prompt_block_definitions"
branch_labels = None
depends_on = None
backward_compatible = False

_PREVIOUS_DEFAULT = (
    '{"autocomplete":"openai/gpt-5.4-mini","conversation_title":"openai/gpt-5.4-mini",'
    '"follow_up_suggestions":"openai/gpt-5.4-mini","welcome_intro":"openai/gpt-5.4-mini",'
    '"conversation_topics":"openai/gpt-5.4-mini"}'
)


def upgrade() -> None:
    op.execute(sa.text("ALTER TABLE tenant_config ALTER COLUMN llm_helper_models SET DEFAULT '{}'::jsonb"))


def downgrade() -> None:
    op.execute(
        sa.text(f"ALTER TABLE tenant_config ALTER COLUMN llm_helper_models SET DEFAULT '{_PREVIOUS_DEFAULT}'::jsonb")
    )
