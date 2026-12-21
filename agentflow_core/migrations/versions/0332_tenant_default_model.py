"""Tenants carry a Default model; new agents store no model or sampling defaults."""

from alembic import op
import sqlalchemy as sa

revision = "0332_tenant_default_model"
down_revision = "0331_agent_available"
branch_labels = None
depends_on = None
backward_compatible = False

_PREVIOUS_AGENT_LLM_CONFIG_DEFAULT = (
    '{"model": "openai/gpt-5.4", "temperature": 1.0, "max_tokens": 16384, '
    '"top_p": 1.0, "frequency_penalty": 0.0, "presence_penalty": 0.0}'
)


def upgrade() -> None:
    op.add_column("tenant_config", sa.Column("default_model", sa.String(length=255), nullable=True))
    op.alter_column(
        "agents",
        "llm_config",
        existing_type=sa.JSON(),
        existing_nullable=False,
        server_default=sa.text("'{}'::json"),
    )


def downgrade() -> None:
    op.alter_column(
        "agents",
        "llm_config",
        existing_type=sa.JSON(),
        existing_nullable=False,
        server_default=sa.text(f"'{_PREVIOUS_AGENT_LLM_CONFIG_DEFAULT}'::json"),
    )
    op.drop_column("tenant_config", "default_model")
