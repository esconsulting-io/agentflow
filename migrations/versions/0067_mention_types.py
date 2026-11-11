"""Add tenant-configurable mention type catalog.

Revision ID: 0067_mention_types
Revises: 0066_conversations_last_message_at
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0067_mention_types"
down_revision = "0066_conversations_last_message_at"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.create_table(
        "mention_types",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("key", sa.String(length=64), nullable=False),
        sa.Column("label", sa.String(length=255), nullable=False),
        sa.Column("description", sa.String(length=1024), nullable=False, server_default=""),
        sa.Column("trigger", sa.String(length=4), nullable=False, server_default="@"),
        sa.Column("icon", sa.String(length=100), nullable=False, server_default="keyword-tag"),
        sa.Column("icon_color", sa.String(length=64), nullable=False, server_default="gray"),
        sa.Column("provider_key", sa.String(length=64), nullable=False),
        sa.Column(
            "source_config",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "display_config",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "drawer_config",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "enrichment_config",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("created_by_user_id", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("is_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.CheckConstraint("key ~ '^[a-z0-9_]+$'", name="check_mention_types_key"),
        sa.CheckConstraint("provider_key ~ '^[a-z0-9_]+$'", name="check_mention_types_provider_key"),
        sa.CheckConstraint("length(btrim(trigger)) > 0", name="check_mention_types_trigger_nonempty"),
    )
    op.create_index(
        "idx_mention_types_key",
        "mention_types",
        ["key"],
        unique=True,
        postgresql_where=sa.text("is_active = true"),
    )
    op.create_index("idx_mention_types_is_active", "mention_types", ["is_active"])
    op.create_index("idx_mention_types_trigger", "mention_types", ["trigger"])
    op.create_index("idx_mention_types_provider", "mention_types", ["provider_key"])


def downgrade() -> None:
    op.drop_index("idx_mention_types_provider", table_name="mention_types")
    op.drop_index("idx_mention_types_trigger", table_name="mention_types")
    op.drop_index("idx_mention_types_is_active", table_name="mention_types")
    op.drop_index("idx_mention_types_key", table_name="mention_types")
    op.drop_table("mention_types")
