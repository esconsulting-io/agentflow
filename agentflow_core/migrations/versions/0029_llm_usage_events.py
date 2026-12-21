"""Add llm_usage_events table for per-call token + cost tracking.

Every LLM call through LiteLLM will enqueue a row via the persistence_outbox
reconciler (PR 2) so that admin dashboards and per-tenant billing rollups can
run against a durable record. Cost is computed against the canonical model
registry (``framework.llm.model_registry.ModelSpec.cost_per_1k_tokens``) at
write time and stamped with ``pricing_version`` so historical rows stay
auditable when rates change.

Columns of note:

- ``tenant_name`` is kept in the row even though the table is tenant-scoped
  by DB — makes cross-tenant rollups trivial if we ever aggregate offline,
  and it's a cheap TEXT.
- ``principal_type`` is free-form TEXT (``'human' | 'service' | 'system'``)
  rather than a Postgres enum because enums are painful to alter.
- Cached tokens are split into ``cached_tokens`` (cache reads) and
  ``cache_write_tokens`` (cache creation). Anthropic bills reads at 0.1x
  input and writes at 1.25x input — collapsing them would under-bill by
  ~12x on the write portion.
- ``NUMERIC(14, 8)`` for cost columns supports 0.00000001 USD resolution
  and any single-call total, with no float-rounding drift across rollups.
- ``success`` defaults to ``FALSE`` so writers must explicitly mark calls
  that completed — an aborted write on an error path lands as a failure
  row rather than a silent success.

Revision ID: 0029_llm_usage_events
Revises: 0028_normalize_pk_columns_to_id
Create Date: 2026-04-23
"""

from alembic import op
import sqlalchemy as sa

revision = "0029_llm_usage_events"
down_revision = "0028_normalize_pk_columns_to_id"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    # pgcrypto (for gen_random_uuid) is installed by 0001_baseline_schema.
    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS llm_usage_events (
                id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),

                tenant_name       TEXT NOT NULL,
                user_id           TEXT NULL,
                principal_type    TEXT NOT NULL,
                agent_id          TEXT NULL,
                agent_name        TEXT NULL,
                conversation_id   TEXT NULL,
                call_id           TEXT NULL,

                provider          TEXT NOT NULL,
                model_name        TEXT NOT NULL,

                input_tokens        INTEGER NOT NULL DEFAULT 0,
                output_tokens       INTEGER NOT NULL DEFAULT 0,
                cached_tokens       INTEGER NOT NULL DEFAULT 0,
                cache_write_tokens  INTEGER NOT NULL DEFAULT 0,
                reasoning_tokens    INTEGER NOT NULL DEFAULT 0,

                input_cost_usd       NUMERIC(14, 8) NOT NULL DEFAULT 0,
                output_cost_usd      NUMERIC(14, 8) NOT NULL DEFAULT 0,
                cached_cost_usd      NUMERIC(14, 8) NOT NULL DEFAULT 0,
                cache_write_cost_usd NUMERIC(14, 8) NOT NULL DEFAULT 0,
                total_cost_usd       NUMERIC(14, 8) NOT NULL DEFAULT 0,
                pricing_version      TEXT NOT NULL,

                duration_ms       INTEGER NULL,
                success           BOOLEAN NOT NULL DEFAULT FALSE,
                error_type        TEXT NULL,

                metadata          JSONB NOT NULL DEFAULT '{}'::jsonb
            );
            """
        )
    )

    # Primary billing rollup: per-tenant, time-range
    op.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS llm_usage_events_tenant_created_idx "
            "ON llm_usage_events (tenant_name, created_at DESC);"
        )
    )
    # Per-user drill-down; partial because many rows (service/system calls) are NULL user_id
    op.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS llm_usage_events_user_created_idx "
            "ON llm_usage_events (user_id, created_at DESC) WHERE user_id IS NOT NULL;"
        )
    )
    # Per-agent drill-down; partial because ad-hoc calls may have NULL agent_id
    op.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS llm_usage_events_agent_created_idx "
            "ON llm_usage_events (agent_id, created_at DESC) WHERE agent_id IS NOT NULL;"
        )
    )


def downgrade() -> None:
    op.execute(sa.text("DROP INDEX IF EXISTS llm_usage_events_agent_created_idx;"))
    op.execute(sa.text("DROP INDEX IF EXISTS llm_usage_events_user_created_idx;"))
    op.execute(sa.text("DROP INDEX IF EXISTS llm_usage_events_tenant_created_idx;"))
    op.execute(sa.text("DROP TABLE IF EXISTS llm_usage_events;"))
