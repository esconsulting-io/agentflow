"""Retain logical KB deletion and physical purge receipts independently of KB rows."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0389_kb_purge_receipts"
down_revision = "0388_budget_opening_ledger"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "knowledge_base_deletions",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("kb_id", UUID(as_uuid=True), nullable=False),
        sa.Column("kb_created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("requested_by_user_id", sa.String(255), nullable=True),
        sa.Column("kb_name", sa.Text(), nullable=True),
        sa.Column("source_paths", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("include_legacy_uploads", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("job_id", sa.String(), sa.ForeignKey("batch_jobs.id", ondelete="SET NULL")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("orphan_verification_digest", sa.Text(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("last_error_code", sa.Text(), nullable=True),
        sa.CheckConstraint("jsonb_typeof(source_paths) = 'array'", name="kb_deletion_source_paths_array"),
    )
    op.create_index(
        "idx_kb_deletions_pending_identity",
        "knowledge_base_deletions",
        ["kb_id"],
        unique=True,
        postgresql_where=sa.text("completed_at IS NULL"),
    )
    op.create_index("idx_kb_deletions_job", "knowledge_base_deletions", ["job_id"], unique=True)
    op.create_table(
        "knowledge_base_storage_writes",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("kb_id", UUID(as_uuid=True), nullable=False),
        sa.Column("kb_created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("object_key", sa.Text(), nullable=False),
        sa.Column("operation", sa.String(16), nullable=False),
        sa.Column("writer_process_id", UUID(as_uuid=True), nullable=False),
        sa.Column("writer_instance", sa.Text(), nullable=False),
        sa.Column("writer_pid", sa.Integer(), nullable=False),
        sa.Column("writer_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("writer_job_id", sa.String(), nullable=True),
        sa.Column("last_error_type", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("idx_kb_storage_writes_identity", "knowledge_base_storage_writes", ["kb_id"])
    op.execute("""
        CREATE FUNCTION guard_kb_purge_identity() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_advisory_xact_lock(hashtextextended('kb-storage:' || NEW.id::text, 0));
            IF EXISTS (SELECT 1 FROM knowledge_base_deletions WHERE kb_id = NEW.id AND completed_at IS NULL) THEN
                RAISE EXCEPTION 'Knowledge base physical purge is pending' USING ERRCODE = '55000';
            END IF;
            RETURN NEW;
        END $$;
    """)
    op.execute(
        "CREATE TRIGGER guard_kb_purge_identity BEFORE INSERT ON knowledge_bases "
        "FOR EACH ROW EXECUTE FUNCTION guard_kb_purge_identity()"
    )


def downgrade() -> None:
    # Losing a pending purge intent would silently abandon retained customer objects.
    bind = op.get_bind()
    pending = bind.execute(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM knowledge_base_deletions WHERE completed_at IS NULL) "
            "OR EXISTS (SELECT 1 FROM knowledge_base_storage_writes)"
        )
    )
    if pending.scalar_one():
        raise RuntimeError("Complete pending knowledge-base purges before downgrading")
    op.execute("DROP TRIGGER guard_kb_purge_identity ON knowledge_bases")
    op.execute("DROP FUNCTION guard_kb_purge_identity()")
    op.drop_table("knowledge_base_storage_writes")
    op.drop_table("knowledge_base_deletions")
