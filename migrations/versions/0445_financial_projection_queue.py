"""Index the financial-only outbox lane without blocking receipt writers.

Revision ID: 0445_financial_projection_queue
Revises: 0444_mcp_cache_freshness
"""

from alembic import op
import sqlalchemy as sa

revision = "0445_financial_projection_queue"
down_revision = "0444_mcp_cache_freshness"
branch_labels = None
depends_on = None
backward_compatible = True

_INDEX = "idx_persistence_outbox_financial_projection"


def upgrade() -> None:
    with op.get_context().autocommit_block():
        valid = (
            op.get_bind()
            .execute(sa.text("SELECT indisvalid FROM pg_index WHERE indexrelid=to_regclass(:name)"), {"name": _INDEX})
            .scalar_one_or_none()
        )
        if valid is True:
            return
        if valid is False:
            op.execute(sa.text(f"DROP INDEX CONCURRENTLY {_INDEX}"))
        op.execute(
            sa.text(f"""CREATE INDEX CONCURRENTLY {_INDEX} ON persistence_outbox(next_retry_at)
            WHERE handler IN ('record_llm_usage', 'record_llm_request_snapshot', 'release_llm_budget_reservations')""")
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {_INDEX}"))
