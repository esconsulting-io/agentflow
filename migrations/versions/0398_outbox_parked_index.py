"""Bounded keyset inspection of retained dead letters without reading payloads."""

from alembic import op

revision = "0398_outbox_parked_index"
down_revision = "0397_catalog_origin_receipts"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("""CREATE INDEX CONCURRENTLY IF NOT EXISTS persistence_outbox_parked_id_idx
            ON persistence_outbox(id) WHERE next_retry_at='infinity'::timestamptz""")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS persistence_outbox_parked_id_idx")
