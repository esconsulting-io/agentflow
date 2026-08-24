"""Add a monotonic transactional head and durable rollback history.

Revision ID: catalog_0002_model_catalog_head
Revises: catalog_0001_model_catalog
Create Date: 2026-08-21
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "catalog_0002_model_catalog_head"
down_revision = "catalog_0001_model_catalog"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "model_catalog_head",
        sa.Column("singleton_id", sa.Integer(), nullable=False),
        sa.Column("snapshot_id", sa.String(length=128), nullable=True),
        sa.Column("revision", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["snapshot_id"],
            ["model_catalog_snapshots.snapshot_id"],
            name="fk_model_catalog_head_snapshot_id",
        ),
        sa.PrimaryKeyConstraint("singleton_id", name="pk_model_catalog_head"),
        sa.CheckConstraint("singleton_id = 1", name="ck_model_catalog_head_singleton"),
    )
    op.create_table(
        "model_catalog_head_history",
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("snapshot_id", sa.String(length=128), nullable=False),
        sa.Column("action", sa.String(length=16), nullable=False),
        sa.Column("committed_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["snapshot_id"],
            ["model_catalog_snapshots.snapshot_id"],
            name="fk_model_catalog_head_history_snapshot_id",
        ),
        sa.PrimaryKeyConstraint("revision", name="pk_model_catalog_head_history"),
        sa.CheckConstraint("action IN ('refresh', 'rollback')", name="ck_model_catalog_history_action"),
    )
    op.create_index(
        "idx_model_catalog_head_history_snapshot",
        "model_catalog_head_history",
        ["snapshot_id", "revision"],
    )
    op.execute(
        """
        WITH newest AS (
            SELECT snapshot_id, stored_at
            FROM model_catalog_snapshots
            ORDER BY stored_at DESC, snapshot_id DESC
            LIMIT 1
        )
        INSERT INTO model_catalog_head (singleton_id, snapshot_id, revision, updated_at)
        SELECT 1, snapshot_id, 1, stored_at FROM newest
        UNION ALL
        SELECT 1, NULL, 0, now() WHERE NOT EXISTS (SELECT 1 FROM newest)
        """
    )
    op.execute(
        """
        INSERT INTO model_catalog_head_history (revision, snapshot_id, action, committed_at)
        SELECT revision, snapshot_id, 'refresh', updated_at
        FROM model_catalog_head
        WHERE snapshot_id IS NOT NULL
        """
    )


def downgrade() -> None:
    op.drop_index("idx_model_catalog_head_history_snapshot", table_name="model_catalog_head_history")
    op.drop_table("model_catalog_head_history")
    op.drop_table("model_catalog_head")
