"""Maintain visibility-map coverage for append-only ledger reporting indexes."""

from alembic import op
import sqlalchemy as sa

revision = "0451_usage_ledger_visibility"
down_revision = "0450_usage_ledger_reporting_indexes"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    # The default 20% insert threshold left a quarter of the live ledger's
    # pages non-visible, making PostgreSQL prefer repeated wide table scans.
    op.execute(sa.text("ALTER TABLE llm_usage_events SET (autovacuum_vacuum_insert_scale_factor = 0.02)"))
    with op.get_context().autocommit_block():
        # Ordinary vacuum permits reads/writes; avoid the optional tail lock.
        op.execute(sa.text("VACUUM (ANALYZE, TRUNCATE FALSE) llm_usage_events"))


def downgrade() -> None:
    op.execute(sa.text("ALTER TABLE llm_usage_events RESET (autovacuum_vacuum_insert_scale_factor)"))
