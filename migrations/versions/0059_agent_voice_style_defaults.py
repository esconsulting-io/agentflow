"""Add per-agent voice and style defaults."""

from alembic import op
import sqlalchemy as sa

revision = "0059_agent_voice_style_defaults"
down_revision = "0058_brand_profile_web_enrichment"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column("agents", sa.Column("voice", sa.String(length=50), nullable=False, server_default="default"))
    op.add_column("agents", sa.Column("style", sa.String(length=50), nullable=False, server_default="default"))


def downgrade() -> None:
    op.drop_column("agents", "style")
    op.drop_column("agents", "voice")
