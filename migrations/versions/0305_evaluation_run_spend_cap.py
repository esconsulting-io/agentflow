"""Per-run evaluation spend cap and the provider-attempt conversation index.

Revision ID: 0305_evaluation_run_spend_cap
Revises: 0304_evaluation_attempt_lifecycle

Consolidates the evaluation stack's step migrations (0258, 0259 on the
#1843 branch) into one revision on the integration chain; each step body is kept verbatim below.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0305_evaluation_run_spend_cap"
down_revision = "0304_evaluation_attempt_lifecycle"
branch_labels = None
depends_on = None
backward_compatible = False


# --- step: 0258_evaluation_run_spend_cap ---


def _upgrade_evaluation_run_spend_cap() -> None:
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


def _downgrade_evaluation_run_spend_cap() -> None:
    with op.get_context().autocommit_block():
        op.execute(sa.text("DROP INDEX CONCURRENTLY IF EXISTS provider_attempt_run_budget_idx"))
    op.drop_constraint("check_evaluation_run_max_cost_positive", "evaluation_runs", type_="check")
    op.drop_column("evaluation_runs", "max_cost_usd")


# --- step: 0259_provider_attempt_conversation_index ---


def _upgrade_provider_attempt_conversation_index() -> None:
    with op.get_context().autocommit_block():
        op.execute(
            sa.text("""
            CREATE INDEX CONCURRENTLY IF NOT EXISTS provider_attempt_conversation_idx
            ON provider_attempt_evidence ((evidence #>> '{dispatch_evidence,conversation_id}'))
            WHERE evidence #>> '{dispatch_evidence,conversation_id}' IS NOT NULL
        """)
        )


def _downgrade_provider_attempt_conversation_index() -> None:
    with op.get_context().autocommit_block():
        op.execute(sa.text("DROP INDEX CONCURRENTLY IF EXISTS provider_attempt_conversation_idx"))


def upgrade() -> None:
    _upgrade_evaluation_run_spend_cap()
    _upgrade_provider_attempt_conversation_index()


def downgrade() -> None:
    _downgrade_provider_attempt_conversation_index()
    _downgrade_evaluation_run_spend_cap()
