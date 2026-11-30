"""Retain per-object deletion work independently of source chunks and KB lifetime."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0404_kb_object_deletion_receipts"
down_revision = "0403_page_citation_handles"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.create_table(
        "knowledge_base_object_deletions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("kb_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("kb_created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("object_keys", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("job_id", sa.String(255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("last_error_code", sa.Text(), nullable=True),
        sa.Column("orphan_verification_digest", sa.Text(), nullable=True),
        sa.CheckConstraint("cardinality(object_keys) BETWEEN 1 AND 1000", name="kb_object_deletion_bounded_keys"),
    )
    op.create_index("idx_kb_object_deletions_job", "knowledge_base_object_deletions", ["job_id"], unique=True)
    op.create_index(
        "idx_kb_object_deletions_pending",
        "knowledge_base_object_deletions",
        ["kb_id"],
        postgresql_where=sa.text("completed_at IS NULL"),
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS(SELECT 1 FROM knowledge_base_object_deletions WHERE completed_at IS NULL)")
    ):
        raise RuntimeError("Complete pending object deletion receipts before downgrading")
    op.drop_table("knowledge_base_object_deletions")
