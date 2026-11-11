"""Persist the selected catalog revision and its successful convergence marker."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0252_tenant_catalog_readiness"
down_revision = "0251_tenant_chat_settings"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade():
    op.create_table(
        "system_catalog_state",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("desired_revision", sa.String(64), nullable=False),
        sa.Column("completed_revision", sa.String(64), nullable=True),
        sa.Column("compatible_revisions", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("schema_heads", postgresql.JSONB(), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        # Convergence ownership: a row lease instead of a session lock, so it
        # holds under transaction pooling and expires if its owner dies.
        sa.Column("lease_owner", sa.String(64), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("id = 1", name="system_catalog_state_singleton"),
    )


def downgrade():
    op.drop_table("system_catalog_state")
