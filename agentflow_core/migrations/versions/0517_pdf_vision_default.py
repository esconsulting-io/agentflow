"""Workspace choice for new PDF indexes. Existing indexes retain their source policy."""

from alembic import op
import sqlalchemy as sa

revision = "0517_pdf_vision_default"
down_revision = "0516_agent_search_schema"
branch_labels = None
depends_on = None
backward_compatible = True
compatible_after = "0516_agent_search_schema"


def upgrade() -> None:
    op.add_column("tenant_config", sa.Column("pdf_vision_model", sa.Text(), nullable=False, server_default="auto"))


def downgrade() -> None:
    op.drop_column("tenant_config", "pdf_vision_model")
