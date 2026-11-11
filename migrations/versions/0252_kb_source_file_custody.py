"""Add durable file custody without rewriting existing indices or source identities.

Revision ID: 0252_kb_source_file_custody
Revises: 0251_tenant_chat_settings

Existing sources need explicit reconciliation; this migration cannot recover
original user filenames from randomized staging keys. A UI rollback must preserve
this custody table and its originals. Schema downgrade is refused while it has data.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0252_kb_source_file_custody"
down_revision = "0251_tenant_chat_settings"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.create_table(
        "kb_source_files",
        sa.Column("kb_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("document_id", sa.String(255), nullable=False),
        sa.Column("object_key", sa.String(1000), nullable=False),
        sa.Column("source_file", sa.String(500), nullable=False),
        sa.Column("original_filename", sa.String(255), nullable=True),
        sa.Column("media_type", sa.String(255), nullable=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("checksum_sha256", sa.String(64), nullable=True),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("generation", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("processing_fingerprint", sa.String(64), nullable=False),
        sa.Column("published_generation", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("error_message", sa.String(1000), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("kb_id", "document_id"),
        sa.ForeignKeyConstraint(["kb_id"], ["knowledge_bases.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("kb_id", "object_key", name="uq_kb_source_files_object_key"),
        sa.CheckConstraint(
            "state IN ('uploaded', 'queued', 'processing', 'indexed', 'empty', 'failed', 'removed')",
            name="ck_kb_source_files_state",
        ),
        sa.CheckConstraint("size_bytes IS NULL OR size_bytes >= 0", name="ck_kb_source_files_size"),
        sa.CheckConstraint(
            "checksum_sha256 IS NULL OR checksum_sha256 ~ '^[0-9a-f]{64}$'", name="ck_kb_source_files_checksum"
        ),
        sa.CheckConstraint(
            "processing_fingerprint ~ '^[0-9a-f]{64}$'", name="ck_kb_source_files_processing_fingerprint"
        ),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE kb_source_files IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM kb_source_files)")):
        raise RuntimeError("Preserve knowledge-base source custody; cannot downgrade a populated source inventory")
    op.drop_table("kb_source_files")
