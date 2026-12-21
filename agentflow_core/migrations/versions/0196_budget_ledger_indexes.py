"""Build tenant-local budget ledger indexes without blocking live writers.

Revision ID: 0196_budget_ledger_indexes
Revises: 0195_provider_extensible_budgets
Create Date: 2026-08-16

This separate revision is intentional.  Entering its autocommit block first
commits and stamps the additive 0188 schema.  Each retry drops any invalid
named concurrent-build remnants before recreating them.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0196_budget_ledger_indexes"
down_revision = "0195_provider_extensible_budgets"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    with op.get_context().autocommit_block():
        statements = (
            "DROP INDEX CONCURRENTLY IF EXISTS llm_usage_events_budget_subject_created_idx",
            "DROP INDEX CONCURRENTLY IF EXISTS idx_persistence_outbox_usage_budget_pending",
            "DROP INDEX CONCURRENTLY IF EXISTS llm_usage_events_tenant_created_idx",
            "DROP INDEX CONCURRENTLY IF EXISTS llm_usage_events_tenant_event_key_idx",
            "DROP INDEX CONCURRENTLY IF EXISTS llm_usage_events_tenant_model_created_idx",
            "DROP INDEX CONCURRENTLY IF EXISTS llm_usage_events_tenant_user_created_idx",
            "DROP INDEX CONCURRENTLY IF EXISTS llm_usage_events_tenant_agent_created_idx",
            "DROP INDEX CONCURRENTLY IF EXISTS llm_usage_events_user_created_idx",
            """CREATE INDEX CONCURRENTLY llm_usage_events_user_created_idx
                ON llm_usage_events (user_id, created_at DESC, id DESC)
                WHERE user_id IS NOT NULL""",
            "DROP INDEX CONCURRENTLY IF EXISTS llm_usage_events_agent_created_idx",
            """CREATE INDEX CONCURRENTLY llm_usage_events_agent_created_idx
                ON llm_usage_events (agent_id, created_at DESC, id DESC)
                WHERE agent_id IS NOT NULL""",
            "DROP INDEX CONCURRENTLY IF EXISTS llm_usage_events_event_key_idx",
            """CREATE UNIQUE INDEX CONCURRENTLY llm_usage_events_event_key_idx
                ON llm_usage_events (usage_event_key) WHERE usage_event_key IS NOT NULL""",
            "DROP INDEX CONCURRENTLY IF EXISTS llm_usage_events_admin_cursor_idx",
            """CREATE INDEX CONCURRENTLY llm_usage_events_admin_cursor_idx
                ON llm_usage_events (created_at, id)""",
            "DROP INDEX CONCURRENTLY IF EXISTS llm_usage_events_subject_cursor_idx",
            """CREATE INDEX CONCURRENTLY llm_usage_events_subject_cursor_idx
                ON llm_usage_events (budget_subject_key, created_at, id)
                WHERE budget_subject_key IS NOT NULL""",
            "DROP INDEX CONCURRENTLY IF EXISTS llm_usage_events_attribution_cursor_idx",
            """CREATE INDEX CONCURRENTLY llm_usage_events_attribution_cursor_idx
                ON llm_usage_events (attribution_subject_key, created_at, id)
                WHERE attribution_subject_key IS NOT NULL""",
            "DROP INDEX CONCURRENTLY IF EXISTS llm_usage_events_resolved_model_cursor_idx",
            """CREATE INDEX CONCURRENTLY llm_usage_events_resolved_model_cursor_idx
                ON llm_usage_events (resolved_model_name, created_at, id)
                WHERE resolved_model_name IS NOT NULL""",
            "DROP INDEX CONCURRENTLY IF EXISTS llm_usage_events_budget_operation_idx",
            """CREATE UNIQUE INDEX CONCURRENTLY llm_usage_events_budget_operation_idx
                ON llm_usage_events (budget_period_start, budget_operation_id)
                WHERE budget_operation_id IS NOT NULL""",
            "DROP INDEX CONCURRENTLY IF EXISTS llm_usage_events_provider_model_cursor_idx",
            """CREATE INDEX CONCURRENTLY llm_usage_events_provider_model_cursor_idx
                ON llm_usage_events (provider, model_name, created_at, id)""",
            "DROP INDEX CONCURRENTLY IF EXISTS llm_usage_events_provider_cursor_idx",
            """CREATE INDEX CONCURRENTLY llm_usage_events_provider_cursor_idx
                ON llm_usage_events (provider, created_at DESC, id DESC)""",
            "DROP INDEX CONCURRENTLY IF EXISTS llm_usage_events_model_cursor_idx",
            """CREATE INDEX CONCURRENTLY llm_usage_events_model_cursor_idx
                ON llm_usage_events (model_name, created_at DESC, id DESC)""",
            "DROP INDEX CONCURRENTLY IF EXISTS llm_usage_events_created_brin_idx",
            """CREATE INDEX CONCURRENTLY llm_usage_events_created_brin_idx
                ON llm_usage_events USING BRIN (created_at)""",
            "DROP INDEX CONCURRENTLY IF EXISTS llm_usage_events_budget_activation_idx",
            """CREATE INDEX CONCURRENTLY llm_usage_events_budget_activation_idx
                ON llm_usage_events (created_at, id)
                WHERE budget_subject_key IS NULL""",
            "DROP INDEX CONCURRENTLY IF EXISTS persistence_outbox_budget_recovery_idx",
            """CREATE INDEX CONCURRENTLY persistence_outbox_budget_recovery_idx
                ON persistence_outbox (usage_budget_period_start, usage_budget_operation_id, created_at)
                WHERE handler = 'record_llm_usage' AND usage_budget_operation_id IS NOT NULL""",
            "DROP INDEX CONCURRENTLY IF EXISTS idx_persistence_outbox_usage_pending",
            "DROP INDEX CONCURRENTLY IF EXISTS persistence_outbox_usage_pending_idx",
            """CREATE INDEX CONCURRENTLY persistence_outbox_usage_pending_idx
                ON persistence_outbox (usage_created_at, usage_user_id)
                INCLUDE (usage_event_key, usage_principal_type, usage_total_cost_usd)
                WHERE handler = 'record_llm_usage' AND usage_event_key IS NOT NULL""",
            "DROP INDEX CONCURRENTLY IF EXISTS persistence_outbox_budget_activation_idx",
            """CREATE INDEX CONCURRENTLY persistence_outbox_budget_activation_idx
                ON persistence_outbox (created_at, id)
                WHERE handler = 'record_llm_usage' AND usage_budget_subject_key IS NULL""",
        )
        for statement in statements:
            op.execute(sa.text(statement))


def downgrade() -> None:
    raise RuntimeError(
        "0196_budget_ledger_indexes is forward-only; restore from backup rather than removing financial indexes"
    )
