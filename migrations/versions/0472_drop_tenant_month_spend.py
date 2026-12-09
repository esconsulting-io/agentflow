"""Drop the ``tenant_month_spend`` counter; ``llm_usage_events`` is the only record of LLM spend (CQ-037).

0208 added the counter for the per-call budget preflight. That preflight now reads the funder authority, usage
pages read ``usage_summary_*``, and the counter's only reader left (``framework/billing/monthly_spend.py``) had no
production caller. It still cost an extra upsert on every ledger insert and every usage adjustment.

What goes: the table, its ``AFTER INSERT`` trigger on the ledger (``apply_tenant_month_spend``) and the counter
update inside the adjustment trigger.

What stays, renamed off the counter:

* ``reject_llm_usage_event_input_change`` / ``llm_usage_events_inputs_immutable``: the 0208 ``BEFORE UPDATE`` guard
  that freezes ``tenant_name``, ``created_at``, ``total_cost_usd``, ``user_id`` and ``principal_type`` on the ledger.
* ``validate_llm_usage_adjustment`` / ``llm_usage_adjustments_validate``: the 0215 adjustment checks (current
  accounting contract, not a budgeted event, effective cost never negative), without the counter update.

Downgrade restores 0208/0215's objects and rebuilds the counter for the current and previous UTC month from the
ledger plus adjustments, the window 0208's backfill covered.
"""

from alembic import op

revision = "0472_drop_tenant_month_spend"
down_revision = "0478_oauth_flow_states"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION reject_llm_usage_event_input_change()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF NEW.tenant_name IS DISTINCT FROM OLD.tenant_name
               OR NEW.created_at IS DISTINCT FROM OLD.created_at
               OR NEW.total_cost_usd IS DISTINCT FROM OLD.total_cost_usd
               OR NEW.user_id IS DISTINCT FROM OLD.user_id
               OR NEW.principal_type IS DISTINCT FROM OLD.principal_type
            THEN
                RAISE EXCEPTION
                    'llm_usage_events row % is the ledger of record; '
                    'tenant_name, created_at, total_cost_usd, user_id and principal_type are immutable',
                    OLD.id
                    USING ERRCODE = 'restrict_violation';
            END IF;

            RETURN NEW;
        END;
        $$;

        CREATE TRIGGER llm_usage_events_inputs_immutable
        BEFORE UPDATE ON llm_usage_events
        FOR EACH ROW
        EXECUTE FUNCTION reject_llm_usage_event_input_change();

        DROP TRIGGER llm_usage_events_counter_inputs_immutable ON llm_usage_events;
        DROP FUNCTION reject_tenant_month_spend_input_change();
    """)
    op.execute("""
        CREATE FUNCTION validate_llm_usage_adjustment()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            event_contract_version smallint;
            event_budget_operation_id uuid;
            event_effective_cost numeric;
        BEGIN
            -- Serialize corrections for one event before checking the
            -- event-wide effective cost. FOR NO KEY UPDATE remains
            -- compatible with the foreign-key key-share lock acquired by
            -- concurrent adjustment inserts.
            SELECT accounting_contract_version, budget_operation_id
            INTO STRICT event_contract_version, event_budget_operation_id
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

            -- The scoped budget journal folds immutable settle events and has
            -- no signed, repeatable correction event. Do not let reporting
            -- diverge silently from live enforcement.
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
            RETURN NEW;
        END;
        $$;

        CREATE TRIGGER llm_usage_adjustments_validate
        AFTER INSERT ON llm_usage_adjustments
        FOR EACH ROW EXECUTE FUNCTION validate_llm_usage_adjustment();

        DROP TRIGGER llm_usage_adjustments_month_spend ON llm_usage_adjustments;
        DROP FUNCTION apply_llm_usage_adjustment_to_month_spend();
    """)
    op.execute("""
        DROP TRIGGER llm_usage_events_tenant_month_spend ON llm_usage_events;
        DROP FUNCTION apply_tenant_month_spend();
        DROP TABLE tenant_month_spend;
    """)


def downgrade() -> None:
    op.execute("""
        CREATE TABLE tenant_month_spend (
            tenant_name TEXT NOT NULL,
            month DATE NOT NULL,
            user_id TEXT NOT NULL,
            principal_type TEXT NOT NULL,
            total_cost_usd NUMERIC NOT NULL DEFAULT 0,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT tenant_month_spend_pkey PRIMARY KEY (tenant_name, month, user_id, principal_type),
            CONSTRAINT check_tenant_month_spend_month_is_first_of_month
                CHECK (EXTRACT(DAY FROM month) = 1),
            CONSTRAINT check_tenant_month_spend_total_cost_non_negative
                CHECK (total_cost_usd >= 0),
            CONSTRAINT ck_tenant_month_spend_principal_type
                CHECK (principal_type IN ('human', 'service', 'system'))
        )
    """)
    op.execute("""
        CREATE FUNCTION apply_tenant_month_spend()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            INSERT INTO tenant_month_spend (
                tenant_name, month, user_id, principal_type, total_cost_usd, updated_at
            )
            VALUES (
                NEW.tenant_name,
                DATE_TRUNC('month', NEW.created_at AT TIME ZONE 'UTC')::date,
                COALESCE(NEW.user_id, ''),
                NEW.principal_type,
                NEW.total_cost_usd,
                NOW()
            )
            ON CONFLICT (tenant_name, month, user_id, principal_type) DO UPDATE
            SET total_cost_usd = tenant_month_spend.total_cost_usd + EXCLUDED.total_cost_usd,
                updated_at = NOW();

            RETURN NEW;
        END;
        $$;

        CREATE TRIGGER llm_usage_events_tenant_month_spend
        AFTER INSERT ON llm_usage_events
        FOR EACH ROW
        EXECUTE FUNCTION apply_tenant_month_spend();
    """)
    op.execute("""
        CREATE FUNCTION reject_tenant_month_spend_input_change()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF NEW.tenant_name IS DISTINCT FROM OLD.tenant_name
               OR NEW.created_at IS DISTINCT FROM OLD.created_at
               OR NEW.total_cost_usd IS DISTINCT FROM OLD.total_cost_usd
               OR NEW.user_id IS DISTINCT FROM OLD.user_id
               OR NEW.principal_type IS DISTINCT FROM OLD.principal_type
            THEN
                RAISE EXCEPTION
                    'llm_usage_events row % is counted in tenant_month_spend; '
                    'tenant_name, created_at, total_cost_usd, user_id and principal_type are immutable',
                    OLD.id
                    USING ERRCODE = 'restrict_violation';
            END IF;

            RETURN NEW;
        END;
        $$;

        CREATE TRIGGER llm_usage_events_counter_inputs_immutable
        BEFORE UPDATE ON llm_usage_events
        FOR EACH ROW
        EXECUTE FUNCTION reject_tenant_month_spend_input_change();

        DROP TRIGGER llm_usage_events_inputs_immutable ON llm_usage_events;
        DROP FUNCTION reject_llm_usage_event_input_change();
    """)
    op.execute("""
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
            IF NOT FOUND AND event_month >= counter_window_start THEN
                RAISE EXCEPTION 'usage event % has no month-spend counter row', NEW.usage_event_id;
            END IF;
            RETURN NEW;
        END;
        $$;

        CREATE TRIGGER llm_usage_adjustments_month_spend
        AFTER INSERT ON llm_usage_adjustments
        FOR EACH ROW EXECUTE FUNCTION apply_llm_usage_adjustment_to_month_spend();

        DROP TRIGGER llm_usage_adjustments_validate ON llm_usage_adjustments;
        DROP FUNCTION validate_llm_usage_adjustment();
    """)
    # Same window as 0208's backfill: the current and previous UTC month, ledger plus adjustments.
    op.execute("""
        INSERT INTO tenant_month_spend (tenant_name, month, user_id, principal_type, total_cost_usd, updated_at)
        SELECT
            event.tenant_name,
            DATE_TRUNC('month', event.created_at AT TIME ZONE 'UTC')::date,
            COALESCE(event.user_id, ''),
            event.principal_type,
            SUM(event.total_cost_usd + COALESCE(adjusted.amount_usd, 0)),
            NOW()
        FROM llm_usage_events event
        LEFT JOIN (
            SELECT usage_event_id, SUM(amount_usd) AS amount_usd
            FROM llm_usage_adjustments
            GROUP BY usage_event_id
        ) adjusted ON adjusted.usage_event_id = event.id
        WHERE event.created_at >= (
            (DATE_TRUNC('month', NOW() AT TIME ZONE 'UTC') - INTERVAL '1 month') AT TIME ZONE 'UTC'
        )
        GROUP BY 1, 2, 3, 4
    """)
