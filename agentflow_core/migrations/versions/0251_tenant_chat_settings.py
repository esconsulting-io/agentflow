"""Add shared chat preferences without copying any user's personal settings.

Revision ID: 0251_tenant_chat_settings
Revises: 0250_conversation_root_turn_leases
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0251_tenant_chat_settings"
down_revision = "0250_conversation_root_turn_leases"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column(
        "tenant_config",
        sa.Column("chat_settings", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
    )


def downgrade() -> None:
    op.drop_column("tenant_config", "chat_settings")
