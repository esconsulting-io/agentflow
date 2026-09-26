"""Persist an optional per-run spend cap and index run-capped provider attempts.

The cap is admitted in Redis beside the user and funder caps; the index serves
the worker-owned rebuild of the tenant run projection, never admission.
"""

from alembic import op
import sqlalchemy as sa

revision = "0257_evaluation_run_spend_cap"
down_revision = "0256_backfill_evaluation_candidate_answers"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("evaluation_runs", sa.Column("max_cost_usd", sa.Numeric(18, 8), nullable=True))
    op.create_check_constraint("check_evaluation_run_max_cost_positive", "evaluation_runs", "max_cost_usd > 0")
    with op.get_context().autocommit_block():
        op.execute(
            sa.text("""
            CREATE INDEX CONCURRENTLY IF NOT EXISTS provider_attempt_run_budget_idx
            ON provider_attempt_evidence (tenant_name)
            WHERE (evidence #>> '{dispatch_evidence,funding,run_budget,run_id}') IS NOT NULL
        """)
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(sa.text("DROP INDEX CONCURRENTLY IF EXISTS provider_attempt_run_budget_idx"))
    op.drop_constraint("check_evaluation_run_max_cost_positive", "evaluation_runs", type_="check")
    op.drop_column("evaluation_runs", "max_cost_usd")
