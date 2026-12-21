"""Persist attempt price snapshots and append-only usage adjustments.

Revision ID: 0215_attempt_price_snapshots
Revises: 0214_budget_change_audit
Create Date: 2026-09-04
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0215_attempt_price_snapshots"
down_revision = "0214_budget_change_audit"
branch_labels = None
depends_on = None
backward_compatible = False


_CHARGE_CONSTRAINT = """
COALESCE((
    accounting_contract_version = 1
    AND usage_event_digest ~ '^[0-9a-f]{64}$'
    AND (
        (
            success IS FALSE
            AND billable_line_items IS NULL
            AND charge_source IS NULL
            AND charge_currency IS NULL
            AND charge_digest IS NULL
            AND charge_source_reference IS NULL
            AND installation_id IS NULL
            AND billing_scope_id IS NULL
            AND credential_version_id IS NULL
            AND rate_card_id IS NULL
            AND (
                (price_snapshot IS NULL AND price_snapshot_digest IS NULL)
                OR (
                    jsonb_typeof(price_snapshot) = 'object'
                    AND price_snapshot->>'schema' = 'agentflow.attempt_price_snapshot.v1'
                    AND price_snapshot->>'currency' = 'USD'
                    AND price_snapshot->>'provider' = provider
                    AND price_snapshot->>'model_name' = model_name
                    AND price_snapshot->>'source_reference' <> ''
                    AND price_snapshot->>'digest' = price_snapshot_digest
                    AND price_snapshot_digest ~ '^[0-9a-f]{64}$'
                    AND jsonb_typeof(price_snapshot->'rates') = 'array'
                    AND jsonb_array_length(price_snapshot->'rates') > 0
                )
            )
            AND input_cost_usd = 0
            AND output_cost_usd = 0
            AND cached_cost_usd = 0
            AND cache_write_cost_usd = 0
            AND total_cost_usd = 0
        )
        OR (
            jsonb_typeof(billable_line_items) = 'array'
            AND jsonb_array_length(billable_line_items) > 0
            AND charge_source IN ('rate_card', 'provider_receipt', 'estimated_ceiling')
            AND charge_currency = 'USD'
            AND charge_digest ~ '^[0-9a-f]{64}$'
            AND charge_source_reference IS NOT NULL
            AND charge_source_reference <> ''
            AND charge_source_reference = btrim(charge_source_reference)
            AND installation_id IS NOT NULL
            AND installation_id <> ''
            AND installation_id = btrim(installation_id)
            AND billing_scope_id IS NOT NULL
            AND billing_scope_id <> ''
            AND billing_scope_id = btrim(billing_scope_id)
            AND credential_version_id IS NOT NULL
            AND credential_version_id <> ''
            AND credential_version_id = btrim(credential_version_id)
            AND (
                (price_snapshot IS NULL AND price_snapshot_digest IS NULL)
                OR (
                    jsonb_typeof(price_snapshot) = 'object'
                    AND price_snapshot->>'schema' = 'agentflow.attempt_price_snapshot.v1'
                    AND price_snapshot->>'currency' = 'USD'
                    AND price_snapshot->>'provider' = provider
                    AND price_snapshot->>'model_name' = model_name
                    AND price_snapshot->>'source_reference' <> ''
                    AND price_snapshot->>'digest' = price_snapshot_digest
                    AND price_snapshot_digest ~ '^[0-9a-f]{64}$'
                    AND jsonb_typeof(price_snapshot->'rates') = 'array'
                    AND jsonb_array_length(price_snapshot->'rates') > 0
                )
            )
            AND (
                (
                    charge_source IN ('rate_card', 'estimated_ceiling')
                    AND input_cost_usd + output_cost_usd + cached_cost_usd + cache_write_cost_usd
                        = total_cost_usd
                    AND (
                        (
                            rate_card_id IS NOT NULL
                            AND rate_card_id <> ''
                            AND rate_card_id = btrim(rate_card_id)
                            AND rate_card_id = charge_source_reference
                        )
                        OR (
                            price_snapshot IS NOT NULL
                            AND price_snapshot->>'source_reference' = charge_source_reference
                        )
                    )
                )
                OR (
                    (
                        charge_source = 'provider_receipt'
                        OR (
                            charge_source = 'estimated_ceiling'
                            AND (
                                price_snapshot IS NULL
                                OR (
                                    total_cost_usd = (price_snapshot->>'ceiling_usd')::numeric
                                    AND charge_source_reference =
                                        'attempt_price_snapshot:' || price_snapshot_digest
                                )
                            )
                        )
                    )
                    AND input_cost_usd = 0
                    AND output_cost_usd = 0
                    AND cached_cost_usd = 0
                    AND cache_write_cost_usd = 0
                    AND rate_card_id IS NULL
                )
            )
        )
    )
), FALSE)
"""

_LEGACY_CHARGE_CONSTRAINT = """
COALESCE((
    accounting_contract_version = 1
    AND usage_event_digest ~ '^[0-9a-f]{64}$'
    AND (
        (
            success IS FALSE
            AND billable_line_items IS NULL
            AND charge_source IS NULL
            AND charge_currency IS NULL
            AND charge_digest IS NULL
            AND charge_source_reference IS NULL
            AND installation_id IS NULL
            AND billing_scope_id IS NULL
            AND credential_version_id IS NULL
            AND rate_card_id IS NULL
            AND input_cost_usd = 0
            AND output_cost_usd = 0
            AND cached_cost_usd = 0
            AND cache_write_cost_usd = 0
            AND total_cost_usd = 0
        )
        OR (
            jsonb_typeof(billable_line_items) = 'array'
            AND jsonb_array_length(billable_line_items) > 0
            AND charge_source IN ('rate_card', 'provider_receipt', 'estimated_ceiling')
            AND charge_currency = 'USD'
            AND charge_digest ~ '^[0-9a-f]{64}$'
            AND charge_source_reference IS NOT NULL
            AND charge_source_reference <> ''
            AND charge_source_reference = btrim(charge_source_reference)
            AND installation_id IS NOT NULL
            AND installation_id <> ''
            AND installation_id = btrim(installation_id)
            AND billing_scope_id IS NOT NULL
            AND billing_scope_id <> ''
            AND billing_scope_id = btrim(billing_scope_id)
            AND credential_version_id IS NOT NULL
            AND credential_version_id <> ''
            AND credential_version_id = btrim(credential_version_id)
            AND (
                (
                    charge_source IN ('rate_card', 'estimated_ceiling')
                    AND input_cost_usd + output_cost_usd + cached_cost_usd + cache_write_cost_usd
                        = total_cost_usd
                    AND rate_card_id IS NOT NULL
                    AND rate_card_id <> ''
                    AND rate_card_id = btrim(rate_card_id)
                    AND rate_card_id = charge_source_reference
                )
                OR (
                    charge_source IN ('provider_receipt', 'estimated_ceiling')
                    AND input_cost_usd = 0
                    AND output_cost_usd = 0
                    AND cached_cost_usd = 0
                    AND cache_write_cost_usd = 0
                    AND rate_card_id IS NULL
                )
            )
        )
    )
), FALSE)
"""


def upgrade() -> None:
    op.execute(sa.text("SET LOCAL lock_timeout = '5s'"))
    op.execute(sa.text("SET LOCAL statement_timeout = '5min'"))
    op.add_column("llm_usage_events", sa.Column("price_snapshot", postgresql.JSONB(), nullable=True))
    op.add_column("llm_usage_events", sa.Column("price_snapshot_digest", sa.Text(), nullable=True))
    op.drop_constraint(
        "llm_usage_events_execution_charge_envelope_check",
        "llm_usage_events",
        type_="check",
    )
    op.create_check_constraint(
        "llm_usage_events_execution_charge_envelope_check",
        "llm_usage_events",
        _CHARGE_CONSTRAINT,
        postgresql_not_valid=True,
    )
    op.create_table(
        "llm_usage_adjustments",
        sa.Column("id", postgresql.UUID(as_uuid=True), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("adjustment_key", sa.Text(), nullable=False),
        sa.Column("usage_event_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("amount_usd", sa.Numeric(), nullable=False),
        sa.Column("currency", sa.Text(), nullable=False),
        sa.Column("actor_id", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("metadata", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("adjustment_digest", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("amount_usd <> 0", name="llm_usage_adjustments_nonzero_amount_check"),
        sa.CheckConstraint("currency = 'USD'", name="llm_usage_adjustments_currency_check"),
        sa.CheckConstraint(
            "actor_id <> '' AND actor_id = btrim(actor_id) AND reason <> '' AND reason = btrim(reason)",
            name="llm_usage_adjustments_actor_reason_check",
        ),
        sa.CheckConstraint(
            "adjustment_digest ~ '^[0-9a-f]{64}$'",
            name="llm_usage_adjustments_digest_check",
        ),
        sa.ForeignKeyConstraint(
            ["usage_event_id"],
            ["llm_usage_events.id"],
            name="llm_usage_adjustments_usage_event_fkey",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="llm_usage_adjustments_pkey"),
        sa.UniqueConstraint("adjustment_key", name="llm_usage_adjustments_key_key"),
    )
    op.create_index(
        "llm_usage_adjustments_event_created_idx",
        "llm_usage_adjustments",
        ["usage_event_id", "created_at", "id"],
    )
    op.execute(
        sa.text(
            """
            CREATE FUNCTION apply_llm_usage_adjustment_to_month_spend()
            RETURNS trigger
            LANGUAGE plpgsql
            AS $$
            DECLARE
                event_tenant_name text;
                event_created_at timestamptz;
                event_user_id text;
                event_principal_type text;
                event_contract_version smallint;
                event_budget_operation_id uuid;
                event_effective_cost numeric;
                event_month date;
                counter_window_start date;
            BEGIN
                -- Serialize corrections for one event before checking the
                -- event-wide effective cost. FOR NO KEY UPDATE remains
                -- compatible with the foreign-key key-share lock acquired by
                -- concurrent adjustment inserts.
                SELECT tenant_name, created_at, user_id, principal_type,
                       accounting_contract_version, budget_operation_id
                INTO STRICT event_tenant_name, event_created_at, event_user_id,
                            event_principal_type, event_contract_version,
                            event_budget_operation_id
                FROM llm_usage_events
                WHERE id = NEW.usage_event_id
                FOR NO KEY UPDATE;

                IF event_contract_version IS DISTINCT FROM 1 THEN
                    RAISE EXCEPTION
                        'usage adjustment % cannot target legacy usage event %',
                        NEW.adjustment_key, NEW.usage_event_id
                        USING ERRCODE = '23514',
                              CONSTRAINT = 'llm_usage_adjustments_current_contract_check';
                END IF;

                -- The scoped budget journal currently folds immutable settle
                -- events and has no signed, repeatable correction event. Do
                -- not let reporting diverge silently from live enforcement.
                IF event_budget_operation_id IS NOT NULL THEN
                    RAISE EXCEPTION
                        'usage adjustment % cannot target budgeted usage event %',
                        NEW.adjustment_key, NEW.usage_event_id
                        USING ERRCODE = '23514',
                              CONSTRAINT = 'llm_usage_adjustments_budget_counter_unsupported';
                END IF;

                SELECT event.total_cost_usd + COALESCE(SUM(adjustment.amount_usd), 0)
                INTO STRICT event_effective_cost
                FROM llm_usage_events event
                LEFT JOIN llm_usage_adjustments adjustment
                  ON adjustment.usage_event_id = event.id
                WHERE event.id = NEW.usage_event_id
                GROUP BY event.total_cost_usd;
                IF event_effective_cost < 0 THEN
                    RAISE EXCEPTION
                        'usage adjustment % would make effective cost negative for usage event %',
                        NEW.adjustment_key, NEW.usage_event_id
                        USING ERRCODE = '23514',
                              CONSTRAINT = 'llm_usage_adjustments_nonnegative_effective_cost';
                END IF;

                event_month := DATE_TRUNC('month', event_created_at AT TIME ZONE 'UTC')::date;
                counter_window_start := (
                    DATE_TRUNC('month', CURRENT_TIMESTAMP AT TIME ZONE 'UTC') - INTERVAL '1 month'
                )::date;
                UPDATE tenant_month_spend
                SET total_cost_usd = total_cost_usd + NEW.amount_usd,
                    updated_at = NOW()
                WHERE tenant_name = event_tenant_name
                  AND month = event_month
                  AND user_id = COALESCE(event_user_id, '')
                  AND principal_type = event_principal_type;
                -- Migration 0208 guarantees counter coverage for the current and
                -- previous UTC month only. Older corrections remain authoritative
                -- ledger entries even when no historical cache row exists.
                IF NOT FOUND AND event_month >= counter_window_start THEN
                    RAISE EXCEPTION 'usage event % has no month-spend counter row', NEW.usage_event_id;
                END IF;
                RETURN NEW;
            END;
            $$;

            CREATE TRIGGER llm_usage_adjustments_month_spend
            AFTER INSERT ON llm_usage_adjustments
            FOR EACH ROW EXECUTE FUNCTION apply_llm_usage_adjustment_to_month_spend();

            CREATE FUNCTION reject_llm_usage_adjustment_mutation()
            RETURNS trigger
            LANGUAGE plpgsql
            AS $$
            BEGIN
                RAISE EXCEPTION 'LLM usage adjustments are append-only' USING ERRCODE = '55000';
            END;
            $$;

            CREATE TRIGGER llm_usage_adjustments_immutable
            BEFORE UPDATE OR DELETE ON llm_usage_adjustments
            FOR EACH ROW EXECUTE FUNCTION reject_llm_usage_adjustment_mutation();
            """
        )
    )
    # Alembic may run multiple revisions in one transaction. Do not leave this
    # migration's defensive timeouts in force for later revisions.
    op.execute(sa.text("SET LOCAL lock_timeout = DEFAULT"))
    op.execute(sa.text("SET LOCAL statement_timeout = DEFAULT"))


def downgrade() -> None:
    op.execute(sa.text("LOCK TABLE llm_usage_events IN SHARE ROW EXCLUSIVE MODE"))
    op.execute(sa.text("LOCK TABLE llm_usage_adjustments IN SHARE ROW EXCLUSIVE MODE"))
    evidence_exists = (
        op.get_bind()
        .execute(
            sa.text(
                """
            SELECT EXISTS (SELECT 1 FROM llm_usage_adjustments)
                OR EXISTS (
                    SELECT 1 FROM llm_usage_events
                    WHERE price_snapshot IS NOT NULL OR price_snapshot_digest IS NOT NULL
                )
            """
            )
        )
        .scalar_one()
    )
    if evidence_exists:
        raise RuntimeError("Cannot downgrade while attempt price snapshots or usage adjustments exist")
    op.execute(sa.text("DROP TRIGGER IF EXISTS llm_usage_adjustments_immutable ON llm_usage_adjustments"))
    op.execute(sa.text("DROP FUNCTION IF EXISTS reject_llm_usage_adjustment_mutation()"))
    op.execute(sa.text("DROP TRIGGER IF EXISTS llm_usage_adjustments_month_spend ON llm_usage_adjustments"))
    op.execute(sa.text("DROP FUNCTION IF EXISTS apply_llm_usage_adjustment_to_month_spend()"))
    op.drop_index("llm_usage_adjustments_event_created_idx", table_name="llm_usage_adjustments")
    op.drop_table("llm_usage_adjustments")
    op.drop_constraint(
        "llm_usage_events_execution_charge_envelope_check",
        "llm_usage_events",
        type_="check",
    )
    op.drop_column("llm_usage_events", "price_snapshot_digest")
    op.drop_column("llm_usage_events", "price_snapshot")
    op.create_check_constraint(
        "llm_usage_events_execution_charge_envelope_check",
        "llm_usage_events",
        _LEGACY_CHARGE_CONSTRAINT,
        postgresql_not_valid=True,
    )
