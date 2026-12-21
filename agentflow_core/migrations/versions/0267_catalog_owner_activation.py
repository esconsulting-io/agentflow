"""Default-inactive barrier for catalog ownership writers and classification."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0267_catalog_owner_activation"
down_revision = "0265_catalog_owner_scope"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.create_index(
        "ix_scoped_resource_bindings_catalog_receipts",
        "scoped_resource_bindings",
        ["resource_type", "resource_id"],
        postgresql_where=sa.text("binding_document @> '{\"scoped_creation\": true}'::jsonb"),
    )
    op.create_table(
        "catalog_ownership_activation",
        sa.Column("id", sa.SmallInteger(), primary_key=True),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("receipt", JSONB(none_as_null=True), nullable=True),
        sa.Column("receipt_sha256", sa.Text(), nullable=True),
        sa.Column("activated_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("id = 1", name="ck_catalog_owner_activation_singleton"),
        sa.CheckConstraint("state IN ('inactive', 'active')", name="ck_catalog_owner_activation_state"),
        sa.CheckConstraint("revision >= 0", name="ck_catalog_owner_activation_revision"),
        sa.CheckConstraint(
            "receipt_sha256 IS NULL OR receipt_sha256 ~ '^[0-9a-f]{64}$'", name="ck_catalog_owner_activation_hash"
        ),
        sa.CheckConstraint(
            "(receipt IS NULL AND receipt_sha256 IS NULL AND activated_at IS NULL AND state = 'inactive') OR "
            "(receipt IS NOT NULL AND receipt_sha256 IS NOT NULL AND activated_at IS NOT NULL)",
            name="ck_catalog_owner_activation_receipt",
        ),
    )
    op.execute("INSERT INTO catalog_ownership_activation (id,state,revision) VALUES (1,'inactive',0)")


def downgrade() -> None:
    connection = op.get_bind()
    recorded = connection.execute(
        sa.text("SELECT 1 FROM catalog_ownership_activation WHERE receipt IS NOT NULL LIMIT 1")
    ).first()
    owned = any(
        connection.execute(sa.text(f"SELECT 1 FROM {table} WHERE owner_scope IS NOT NULL LIMIT 1")).first()
        for table in ("skills", "artifacts")
    )
    if recorded or owned:
        raise RuntimeError("Cannot discard catalog ownership activation after classification or owned writes")
    op.drop_table("catalog_ownership_activation")
    op.drop_index("ix_scoped_resource_bindings_catalog_receipts", table_name="scoped_resource_bindings")
