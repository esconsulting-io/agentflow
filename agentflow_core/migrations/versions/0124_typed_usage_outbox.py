"""Add typed columns for pending LLM usage accounting.

Revision ID: 0124_typed_usage_outbox
Revises: 0123_scheduled_wakeup_principal_identity
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0124_typed_usage_outbox"
down_revision = "0123_scheduled_wakeup_principal_identity"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.add_column("persistence_outbox", sa.Column("usage_event_key", sa.Text(), nullable=True))
    op.add_column("persistence_outbox", sa.Column("usage_tenant_name", sa.Text(), nullable=True))
    op.add_column("persistence_outbox", sa.Column("usage_user_id", sa.Text(), nullable=True))
    op.add_column("persistence_outbox", sa.Column("usage_principal_type", sa.Text(), nullable=True))
    op.add_column("persistence_outbox", sa.Column("usage_created_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("persistence_outbox", sa.Column("usage_total_cost_usd", sa.Numeric(14, 8), nullable=True))

    # Validate legacy payloads before backfilling. Malformed accounting data
    # must stop the migration with an actionable error rather than being
    # silently reassigned to a different month or principal.
    op.execute(
        sa.text(
            """
            CREATE OR REPLACE FUNCTION pg_temp.agentflow_usage_event_at(
                raw_value TEXT
            ) RETURNS TIMESTAMPTZ
            LANGUAGE plpgsql
            AS $$
            BEGIN
                RETURN raw_value::TIMESTAMPTZ;
            EXCEPTION WHEN OTHERS THEN
                RETURN NULL;
            END;
            $$;

            CREATE OR REPLACE FUNCTION pg_temp.agentflow_usage_cost(
                raw_value TEXT
            ) RETURNS NUMERIC
            LANGUAGE plpgsql
            AS $$
            BEGIN
                RETURN raw_value::NUMERIC;
            EXCEPTION WHEN OTHERS THEN
                RETURN NULL;
            END;
            $$;
            """
        )
    )

    op.execute(
        sa.text(
            """
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1
                    FROM persistence_outbox
                    WHERE handler = 'record_llm_usage'
                      AND (
                          jsonb_typeof(payload -> 'usage_event_key') <> 'string'
                          OR NULLIF(payload ->> 'usage_event_key', '') IS NULL
                          OR jsonb_typeof(payload -> 'tenant_name') <> 'string'
                          OR NULLIF(payload ->> 'tenant_name', '') IS NULL
                          OR jsonb_typeof(payload -> 'created_at') <> 'string'
                          OR NULLIF(payload ->> 'created_at', '') IS NULL
                          OR pg_temp.agentflow_usage_event_at(payload ->> 'created_at') IS NULL
                          OR (
                              payload ? 'principal_type'
                              AND (
                                  jsonb_typeof(payload -> 'principal_type') <> 'string'
                                  OR payload ->> 'principal_type' NOT IN ('human', 'service', 'system')
                              )
                          )
                          OR (
                              jsonb_typeof(payload -> 'total_cost_usd') IS DISTINCT FROM 'number'
                              OR (
                                  pg_temp.agentflow_usage_cost(payload ->> 'total_cost_usd') IS NULL
                                  OR pg_temp.agentflow_usage_cost(payload ->> 'total_cost_usd') < 0
                                  OR pg_temp.agentflow_usage_cost(payload ->> 'total_cost_usd') > 999999.99999999
                              )
                          )
                          OR (
                              payload ? 'user_id'
                              AND (
                                  jsonb_typeof(payload -> 'user_id') NOT IN ('string', 'null')
                                  OR (
                                      jsonb_typeof(payload -> 'user_id') = 'string'
                                      AND (
                                          payload ->> 'user_id' = ''
                                          OR payload ->> 'user_id' <> btrim(payload ->> 'user_id')
                                      )
                                  )
                              )
                          )
                      )
                ) THEN
                    RAISE EXCEPTION
                        'record_llm_usage outbox contains malformed typed accounting data; repair it before migration';
                END IF;
            END;
            $$;
            """
        )
    )

    # Existing rows were enqueued before typed columns existed. Backfill one
    # deterministic winner per event key so pending spend remains enforced
    # across the rolling migration without making duplicate retry copies
    # violate the new unique index. Missing legacy principal_type values are
    # the only supported default and represent system work.
    op.execute(
        sa.text(
            """
            WITH candidates AS (
                SELECT
                    id,
                    payload ->> 'usage_event_key' AS event_key,
                    payload ->> 'tenant_name' AS tenant_name,
                    CASE WHEN jsonb_typeof(payload -> 'user_id') = 'string'
                         THEN payload ->> 'user_id' ELSE NULL END AS user_id,
                    CASE WHEN payload ? 'principal_type'
                         THEN payload ->> 'principal_type' ELSE 'system' END AS principal_type,
                    pg_temp.agentflow_usage_event_at(payload ->> 'created_at') AS event_at,
                    pg_temp.agentflow_usage_cost(payload ->> 'total_cost_usd') AS cost_usd,
                    ROW_NUMBER() OVER (
                        PARTITION BY payload ->> 'tenant_name', payload ->> 'usage_event_key'
                        ORDER BY created_at, id
                    ) AS winner
                FROM persistence_outbox
                WHERE handler = 'record_llm_usage'
                  AND jsonb_typeof(payload -> 'usage_event_key') = 'string'
                  AND NULLIF(payload ->> 'usage_event_key', '') IS NOT NULL
                  AND jsonb_typeof(payload -> 'tenant_name') = 'string'
                  AND NULLIF(payload ->> 'tenant_name', '') IS NOT NULL
                  AND jsonb_typeof(payload -> 'total_cost_usd') = 'number'
            )
            UPDATE persistence_outbox outbox
            SET usage_event_key = candidates.event_key,
                usage_tenant_name = candidates.tenant_name,
                usage_user_id = candidates.user_id,
                usage_principal_type = candidates.principal_type,
                usage_created_at = candidates.event_at,
                usage_total_cost_usd = candidates.cost_usd
            FROM candidates
            WHERE outbox.id = candidates.id
              AND candidates.winner = 1
              AND candidates.cost_usd >= 0;
            """
        )
    )
    with op.get_context().autocommit_block():
        op.execute(
            sa.text(
                "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_persistence_outbox_usage_pending "
                "ON persistence_outbox (usage_tenant_name, usage_created_at, usage_user_id) "
                "INCLUDE (usage_event_key, usage_principal_type, usage_total_cost_usd) "
                "WHERE handler = 'record_llm_usage' AND usage_event_key IS NOT NULL"
            )
        )
        op.execute(
            sa.text(
                "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS uq_persistence_outbox_usage_event "
                "ON persistence_outbox (handler, usage_tenant_name, usage_event_key) "
                "WHERE handler = 'record_llm_usage' AND usage_event_key IS NOT NULL"
            )
        )


def downgrade() -> None:
    op.execute(sa.text("DROP INDEX IF EXISTS uq_persistence_outbox_usage_event"))
    op.execute(sa.text("DROP INDEX IF EXISTS idx_persistence_outbox_usage_pending"))
    op.drop_column("persistence_outbox", "usage_total_cost_usd")
    op.drop_column("persistence_outbox", "usage_created_at")
    op.drop_column("persistence_outbox", "usage_principal_type")
    op.drop_column("persistence_outbox", "usage_user_id")
    op.drop_column("persistence_outbox", "usage_tenant_name")
    op.drop_column("persistence_outbox", "usage_event_key")
