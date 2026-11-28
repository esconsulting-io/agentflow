"""Add an explicit workspace decision default; existing model selections stay unchanged."""

from alembic import op
import sqlalchemy as sa

revision = "0383_decision_models"
down_revision = "0380_drop_kb_query_processor_config"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column("tenant_config", sa.Column("default_decision_model", sa.String(255), nullable=True))


def downgrade() -> None:
    op.drop_column("tenant_config", "default_decision_model")
