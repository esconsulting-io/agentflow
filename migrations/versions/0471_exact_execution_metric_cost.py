"""Store ``execution_metrics.total_cost`` as exact NUMERIC instead of double precision (CQ-037).

The column was the last money column stored as a float (DATA-6/float-money). The in-process collector already sums
cost as ``Decimal``; the float column rounded it on write. NUMERIC without a fixed scale matches every other cost
column since ``0211_exact_provider_cost_precision``.

Existing rows: PostgreSQL casts ``double precision`` to ``numeric`` through its shortest round-trip text form, so a
stored ``0.0123`` becomes exactly ``0.0123``; no value changes beyond the float error it already carried.

The type change rewrites ``execution_metrics`` under ``ACCESS EXCLUSIVE``. It is an append-only metrics table (one row
per agent/tool execution) and not on the request path; the operator's lock and statement timeouts from
``migrations/env.py`` bound the wait.
"""

from alembic import op

revision = "0471_exact_execution_metric_cost"
down_revision = "0461_evaluation_timestamptz"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("""
        ALTER TABLE execution_metrics
        ALTER COLUMN total_cost DROP DEFAULT,
        ALTER COLUMN total_cost TYPE numeric USING total_cost::numeric,
        ALTER COLUMN total_cost SET DEFAULT 0
    """)


def downgrade() -> None:
    op.execute("""
        ALTER TABLE execution_metrics
        ALTER COLUMN total_cost DROP DEFAULT,
        ALTER COLUMN total_cost TYPE double precision USING total_cost::double precision,
        ALTER COLUMN total_cost SET DEFAULT '0'::double precision
    """)
