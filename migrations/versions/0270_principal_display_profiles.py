"""Retain scoped display observations independently of expiring auth sessions.

Revision ID: 0270_principal_display_profiles
Revises: 0269_conversation_creation_scope
"""

from alembic import op
import sqlalchemy as sa

revision = "0270_principal_display_profiles"
down_revision = "0269_conversation_creation_scope"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.create_table(
        "principal_display_profiles",
        sa.Column("tenant_name", sa.Text(), primary_key=True),
        sa.Column("principal_id", sa.Text(), primary_key=True),
        sa.Column("scope_partition_key", sa.Text(), primary_key=True),
        sa.Column("display_name", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "display_name = btrim(display_name) AND length(display_name) BETWEEN 1 AND 512",
            name="principal_display_profiles_name",
        ),
        sa.CheckConstraint(
            "source IN ('verified_auth', 'historical_snapshot')", name="principal_display_profiles_source"
        ),
    )


def downgrade() -> None:
    op.drop_table("principal_display_profiles")
