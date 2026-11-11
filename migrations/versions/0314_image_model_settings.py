"""Tenant image-generation default and per-agent override."""

from alembic import op
import sqlalchemy as sa

revision = "0314_image_model_settings"
down_revision = "0313_slack_bots"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column("agents", sa.Column("image_generation_model", sa.String(255), nullable=True))
    op.add_column("tenant_config", sa.Column("default_image_generation_model", sa.String(255), nullable=True))


def downgrade() -> None:
    op.drop_column("tenant_config", "default_image_generation_model")
    op.drop_column("agents", "image_generation_model")
