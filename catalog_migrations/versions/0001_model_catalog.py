"""Create the process-global model catalog snapshot store.

Revision ID: catalog_0001_model_catalog
Revises:
Create Date: 2026-08-20
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "catalog_0001_model_catalog"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "model_catalog_snapshots",
        sa.Column("snapshot_id", sa.String(length=128), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source_versions", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("content_digest", sa.String(length=64), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("stored_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("content_digest ~ '^[0-9a-f]{64}$'", name="ck_model_catalog_snapshots_digest"),
        sa.PrimaryKeyConstraint("snapshot_id", name="pk_model_catalog_snapshots"),
    )
    op.create_index("idx_model_catalog_snapshots_stored_at", "model_catalog_snapshots", ["stored_at"])
    op.execute(
        """
        CREATE FUNCTION reject_model_catalog_snapshot_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION 'model catalog snapshots are immutable';
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_model_catalog_snapshots_immutable
        BEFORE UPDATE OR DELETE ON model_catalog_snapshots
        FOR EACH ROW EXECUTE FUNCTION reject_model_catalog_snapshot_mutation()
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER trg_model_catalog_snapshots_immutable ON model_catalog_snapshots")
    op.execute("DROP FUNCTION reject_model_catalog_snapshot_mutation()")
    op.drop_index("idx_model_catalog_snapshots_stored_at", table_name="model_catalog_snapshots")
    op.drop_table("model_catalog_snapshots")
