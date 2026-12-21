"""Store redacted provider requests in the content-addressed snapshot blob store."""

from alembic import op
import sqlalchemy as sa

revision = "0386_snapshot_provider_blob"
down_revision = "0385_estimated_budget_expiry"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    bind = op.get_bind()
    # The autocommit block below commits the column and its FK together. A retry
    # after an interrupted index build must preserve both.
    if not bind.scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'llm_request_snapshots'::regclass "
            "AND attname = 'provider_request_hash' AND NOT attisdropped)"
        )
    ):
        op.add_column("llm_request_snapshots", sa.Column("provider_request_hash", sa.LargeBinary(), nullable=True))
        op.create_foreign_key(
            "llm_request_snapshots_provider_blob_fk",
            "llm_request_snapshots",
            "llm_request_blobs",
            ["provider_request_hash"],
            ["hash"],
            postgresql_not_valid=True,
        )
    with op.get_context().autocommit_block():
        valid = op.get_bind().scalar(
            sa.text(
                "SELECT indisvalid FROM pg_index "
                "WHERE indexrelid = to_regclass('llm_request_snapshots_provider_hash_idx')"
            )
        )
        if valid is False:
            op.execute("DROP INDEX CONCURRENTLY llm_request_snapshots_provider_hash_idx")
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS llm_request_snapshots_provider_hash_idx "
            "ON llm_request_snapshots (provider_request_hash) WHERE provider_request_hash IS NOT NULL"
        )


def downgrade() -> None:
    raise RuntimeError("Retain the provider request references when rolling back application code")
