"""Add provider-extensible budget authority and partitioned journals.

Revision ID: 0195_provider_extensible_budgets
Revises: 0187_retire_atscale_demo_artifact
Create Date: 2026-08-16

Each tenant database is already an isolation shard.  The hot budget keys below
therefore deliberately omit tenant columns.  Redis will be the atomic admission
plane; PostgreSQL owns policies, fenced capacity grants, append-only operation
evidence, settlement, recovery, and rebuildable reporting projections.
"""

from __future__ import annotations

import hashlib
import json

from alembic import op
import sqlalchemy as sa

revision = "0195_provider_extensible_budgets"
down_revision = "0194_managed_wiki_pages"
branch_labels = None
depends_on = None
backward_compatible = False

_DEFAULT_POLICY_ID = "default"
_DEFAULT_POLICY_VERSION = 1


def _default_policy_document() -> dict[str, object]:
    from config.settings import (
        LLM_BUDGET_PER_TENANT,
        LLM_BUDGET_PER_USER,
        LLM_BUDGET_PER_USER_ENABLED_DEFAULT,
    )

    return {
        "schema_version": 1,
        "monthly_cap_usd": str(LLM_BUDGET_PER_TENANT),
        "user_budget_enabled": LLM_BUDGET_PER_USER_ENABLED_DEFAULT,
        "user_monthly_cap_usd": str(LLM_BUDGET_PER_USER),
        "counter_rules": {},
    }


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            ALTER TABLE scoped_config_overrides
                ADD COLUMN lock_version BIGINT NOT NULL DEFAULT 1;
            ALTER TABLE scoped_config_overrides
                ADD CONSTRAINT scoped_config_overrides_lock_version_check
                CHECK (lock_version > 0);
            """
        )
    )
    # These projections are nullable until the separately resumable activation
    # migrator has captured, backfilled, and reconciled every legacy writer.
    op.execute(
        sa.text(
            """
            ALTER TABLE llm_usage_events
                ADD COLUMN IF NOT EXISTS budget_provider TEXT,
                ADD COLUMN IF NOT EXISTS budget_subject_type TEXT,
                ADD COLUMN IF NOT EXISTS budget_subject_id TEXT,
                ADD COLUMN IF NOT EXISTS budget_subject_key TEXT,
                ADD COLUMN IF NOT EXISTS attribution_provider TEXT,
                ADD COLUMN IF NOT EXISTS attribution_subject_type TEXT,
                ADD COLUMN IF NOT EXISTS attribution_subject_id TEXT,
                ADD COLUMN IF NOT EXISTS attribution_subject_key TEXT,
                ADD COLUMN IF NOT EXISTS budget_period_start DATE,
                ADD COLUMN IF NOT EXISTS budget_policy_id TEXT,
                ADD COLUMN IF NOT EXISTS budget_policy_version BIGINT,
                ADD COLUMN IF NOT EXISTS budget_policy_digest TEXT,
                ADD COLUMN IF NOT EXISTS budget_operation_id UUID,
                ADD COLUMN IF NOT EXISTS budget_reporting_lineage JSONB,
                ADD COLUMN IF NOT EXISTS budget_context_snapshot JSONB,
                ADD COLUMN IF NOT EXISTS requested_model_name TEXT,
                ADD COLUMN IF NOT EXISTS resolved_model_name TEXT,
                ADD COLUMN IF NOT EXISTS served_model_name TEXT,
                ADD COLUMN IF NOT EXISTS operation_name TEXT,
                ADD COLUMN IF NOT EXISTS service_tier TEXT;

            ALTER TABLE persistence_outbox
                ADD COLUMN IF NOT EXISTS usage_budget_period_start DATE,
                ADD COLUMN IF NOT EXISTS usage_budget_subject_key TEXT,
                ADD COLUMN IF NOT EXISTS usage_attribution_subject_key TEXT,
                ADD COLUMN IF NOT EXISTS usage_budget_operation_id UUID,
                ADD COLUMN IF NOT EXISTS usage_budget_event_key TEXT;
            """
        )
    )

    op.execute(
        sa.text(
            """
            CREATE TABLE budget_subjects (
                subject_key TEXT PRIMARY KEY,
                provider TEXT NOT NULL,
                subject_type TEXT NOT NULL,
                subject_id TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                CONSTRAINT budget_subjects_identity_unique UNIQUE (provider, subject_type, subject_id),
                CONSTRAINT budget_subjects_key_check CHECK (length(subject_key) = 64),
                CONSTRAINT budget_subjects_identity_check CHECK (
                    provider <> '' AND provider = btrim(provider)
                    AND subject_type <> '' AND subject_type = btrim(subject_type)
                    AND subject_id <> '' AND subject_id = btrim(subject_id)
                )
            );

            CREATE TABLE budget_dimension_sets (
                dimension_set_key TEXT PRIMARY KEY,
                schema_version SMALLINT NOT NULL,
                dimensions JSONB NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                CONSTRAINT budget_dimension_sets_check CHECK (
                    length(dimension_set_key) = 64
                    AND schema_version > 0
                    AND jsonb_typeof(dimensions) = 'object'
                )
            );

            CREATE TABLE budget_dimension_set_members (
                dimension_set_key TEXT NOT NULL REFERENCES budget_dimension_sets(dimension_set_key) ON DELETE CASCADE,
                dimension_name TEXT NOT NULL,
                dimension_value TEXT NOT NULL,
                PRIMARY KEY (dimension_set_key, dimension_name),
                CONSTRAINT budget_dimension_set_members_check CHECK (
                    dimension_name <> '' AND dimension_name = btrim(dimension_name)
                    AND dimension_value <> '' AND dimension_value = btrim(dimension_value)
                )
            );

            CREATE TABLE budget_reporting_lineages (
                lineage_key TEXT PRIMARY KEY,
                schema_version SMALLINT NOT NULL,
                lineage_document JSONB NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                CONSTRAINT budget_reporting_lineages_check CHECK (
                    length(lineage_key) = 64
                    AND schema_version > 0
                    AND jsonb_typeof(lineage_document) = 'array'
                )
            );

            CREATE TABLE budget_reporting_lineage_members (
                lineage_key TEXT NOT NULL REFERENCES budget_reporting_lineages(lineage_key) ON DELETE CASCADE,
                ordinal SMALLINT NOT NULL,
                provider TEXT NOT NULL,
                subject_type TEXT NOT NULL,
                subject_id TEXT NOT NULL,
                PRIMARY KEY (lineage_key, ordinal),
                CONSTRAINT budget_reporting_lineage_members_check CHECK (
                    ordinal >= 0
                    AND provider <> '' AND provider = btrim(provider)
                    AND subject_type <> '' AND subject_type = btrim(subject_type)
                    AND subject_id <> '' AND subject_id = btrim(subject_id)
                )
            );

            CREATE TABLE budget_policy_versions (
                policy_id TEXT NOT NULL,
                version BIGINT NOT NULL,
                policy_document JSONB NOT NULL,
                policy_digest TEXT NOT NULL,
                created_by_user_id TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY (policy_id, version),
                CONSTRAINT budget_policy_versions_check CHECK (
                    policy_id <> '' AND policy_id = btrim(policy_id) AND length(policy_id) <= 128
                    AND version > 0 AND length(policy_digest) = 64
                    AND jsonb_typeof(policy_document) = 'object'
                )
            );

            CREATE TABLE budget_policy_active (
                policy_id TEXT PRIMARY KEY,
                active_version BIGINT NOT NULL,
                lock_version BIGINT NOT NULL DEFAULT 1,
                updated_by_user_id TEXT,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                CONSTRAINT budget_policy_active_version_fkey
                    FOREIGN KEY (policy_id, active_version)
                    REFERENCES budget_policy_versions(policy_id, version),
                CONSTRAINT budget_policy_active_check CHECK (active_version > 0 AND lock_version > 0)
            );

            CREATE TABLE budget_schema_state (
                singleton_id SMALLINT PRIMARY KEY DEFAULT 1,
                state TEXT NOT NULL,
                owner_generation BIGINT NOT NULL DEFAULT 0,
                compatible_writer_generation BIGINT NOT NULL DEFAULT 0,
                source_snapshot JSONB,
                source_cursor JSONB,
                stable_boundary JSONB,
                rows_captured BIGINT NOT NULL DEFAULT 0,
                rows_backfilled BIGINT NOT NULL DEFAULT 0,
                rows_replayed BIGINT NOT NULL DEFAULT 0,
                policy_digest TEXT,
                reconciliation_digest TEXT,
                error_state JSONB,
                lease_owner TEXT,
                lease_expires_at TIMESTAMPTZ,
                activated_at TIMESTAMPTZ,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                CONSTRAINT budget_schema_state_singleton_check CHECK (singleton_id = 1),
                CONSTRAINT budget_schema_state_value_check CHECK (
                    state IN (
                        'schema_ready', 'capture_ready', 'backfilling', 'catching_up',
                        'validating', 'cutover_fenced', 'active', 'failed'
                    )
                ),
                CONSTRAINT budget_schema_state_counts_check CHECK (
                    owner_generation >= 0 AND compatible_writer_generation >= 0
                    AND rows_captured >= 0 AND rows_backfilled >= 0 AND rows_replayed >= 0
                )
            );

            CREATE TABLE budget_redis_state (
                singleton_id SMALLINT PRIMARY KEY DEFAULT 1,
                redis_epoch BIGINT NOT NULL DEFAULT 1,
                state TEXT NOT NULL DEFAULT 'recovering',
                recovery_generation BIGINT NOT NULL DEFAULT 0,
                recovery_digest TEXT,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                CONSTRAINT budget_redis_state_singleton_check CHECK (singleton_id = 1),
                CONSTRAINT budget_redis_state_check CHECK (
                    redis_epoch > 0 AND recovery_generation >= 0
                    AND state IN ('active', 'recovering', 'fenced')
                    AND (recovery_digest IS NULL OR length(recovery_digest) = 64)
                )
            );

            CREATE TABLE budget_projection_cursors (
                projection_name TEXT PRIMARY KEY,
                cursor_created_at TIMESTAMPTZ NOT NULL DEFAULT '-infinity',
                cursor_event_id UUID NOT NULL DEFAULT '00000000-0000-0000-0000-000000000000',
                version BIGINT NOT NULL DEFAULT 1,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                CONSTRAINT budget_projection_cursors_check CHECK (
                    projection_name <> '' AND projection_name = btrim(projection_name)
                    AND version > 0
                )
            );

            CREATE TABLE budget_monthly_balances (
                period_start DATE NOT NULL,
                counter_key TEXT NOT NULL,
                subject_key TEXT NOT NULL REFERENCES budget_subjects(subject_key),
                counter_kind TEXT NOT NULL,
                dimension_set_key TEXT NOT NULL REFERENCES budget_dimension_sets(dimension_set_key),
                monthly_cap_usd NUMERIC(20, 8) NOT NULL,
                policy_fingerprint TEXT NOT NULL,
                counter_generation BIGINT NOT NULL DEFAULT 1,
                redis_recovery_generation BIGINT NOT NULL DEFAULT 0,
                published_redis_epoch BIGINT NOT NULL DEFAULT 0,
                committed_cost_usd NUMERIC(20, 8) NOT NULL DEFAULT 0,
                unsettled_reserved_usd NUMERIC(20, 8) NOT NULL DEFAULT 0,
                outstanding_granted_usd NUMERIC(20, 8) NOT NULL DEFAULT 0,
                retained_recovery_usd NUMERIC(20, 8) NOT NULL DEFAULT 0,
                settlement_watermark BIGINT NOT NULL DEFAULT 0,
                next_grant_sequence BIGINT NOT NULL DEFAULT 1,
                request_count BIGINT NOT NULL DEFAULT 0,
                over_limit BOOLEAN NOT NULL DEFAULT FALSE,
                version BIGINT NOT NULL DEFAULT 1,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY (period_start, counter_key),
                CONSTRAINT budget_monthly_balances_money_check CHECK (
                    monthly_cap_usd >= 0 AND committed_cost_usd >= 0
                    AND unsettled_reserved_usd >= 0
                    AND outstanding_granted_usd >= 0 AND retained_recovery_usd >= 0
                ),
                CONSTRAINT budget_monthly_balances_state_check CHECK (
                    counter_generation > 0 AND redis_recovery_generation >= 0
                    AND published_redis_epoch >= 0
                    AND settlement_watermark >= 0
                    AND next_grant_sequence > 0 AND request_count >= 0 AND version > 0
                ),
                CONSTRAINT budget_monthly_balances_key_check CHECK (
                    length(counter_key) = 64 AND length(subject_key) = 64
                    AND length(dimension_set_key) = 64 AND length(policy_fingerprint) = 64
                    AND counter_kind <> '' AND counter_kind = btrim(counter_kind)
                )
            );

            CREATE INDEX budget_monthly_balances_subject_period_idx
                ON budget_monthly_balances (subject_key, period_start, counter_kind);
            CREATE INDEX budget_monthly_balances_recovery_generation_idx
                ON budget_monthly_balances (
                    redis_recovery_generation, period_start, counter_key
                );
            CREATE INDEX budget_monthly_balances_published_epoch_idx
                ON budget_monthly_balances (published_redis_epoch, period_start, counter_key);
            CREATE INDEX budget_monthly_balances_retained_recovery_idx
                ON budget_monthly_balances (period_start, counter_key)
                WHERE retained_recovery_usd > 0;

            CREATE TABLE budget_legacy_capture (
                capture_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                source_table TEXT NOT NULL,
                source_id TEXT NOT NULL,
                source_period_start DATE NOT NULL,
                source_updated_at TIMESTAMPTZ NOT NULL,
                processed_at TIMESTAMPTZ,
                captured_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                CONSTRAINT budget_legacy_capture_source_unique UNIQUE (source_table, source_id),
                CONSTRAINT budget_legacy_capture_source_check CHECK (
                    source_table IN ('llm_usage_events', 'persistence_outbox')
                    AND source_id <> '' AND source_id = btrim(source_id)
                )
            );

            CREATE INDEX budget_legacy_capture_pending_idx
                ON budget_legacy_capture (capture_id) WHERE processed_at IS NULL;

            CREATE OR REPLACE FUNCTION capture_legacy_budget_write()
            RETURNS TRIGGER LANGUAGE plpgsql AS $$
            DECLARE
                schema_state TEXT;
                source_identity TEXT;
                source_period DATE;
                source_timestamp TIMESTAMPTZ;
            BEGIN
                SELECT state INTO schema_state
                FROM budget_schema_state
                WHERE singleton_id = 1;

                IF TG_TABLE_NAME = 'llm_usage_events' THEN
                    IF NEW.budget_subject_key IS NOT NULL THEN
                        RETURN NEW;
                    END IF;
                    source_identity := NEW.id::text;
                    source_timestamp := NEW.created_at;
                    source_period := date_trunc('month', NEW.created_at AT TIME ZONE 'UTC')::date;
                ELSE
                    IF NEW.handler <> 'record_llm_usage'
                       OR NEW.usage_budget_subject_key IS NOT NULL THEN
                        RETURN NEW;
                    END IF;
                    source_identity := NEW.id::text;
                    source_timestamp := COALESCE(NEW.usage_created_at, NEW.created_at);
                    source_period := date_trunc(
                        'month', COALESCE(NEW.usage_created_at, NEW.created_at) AT TIME ZONE 'UTC'
                    )::date;
                END IF;

                IF schema_state IN ('cutover_fenced', 'active') THEN
                    RAISE EXCEPTION
                        'legacy budget write rejected after canonical activation (table %, id %)',
                        TG_TABLE_NAME, source_identity
                        USING ERRCODE = '55000';
                END IF;

                INSERT INTO budget_legacy_capture (
                    source_table, source_id, source_period_start, source_updated_at
                ) VALUES (
                    TG_TABLE_NAME, source_identity, source_period, source_timestamp
                ) ON CONFLICT (source_table, source_id) DO UPDATE SET
                    source_period_start = EXCLUDED.source_period_start,
                    source_updated_at = EXCLUDED.source_updated_at,
                    processed_at = NULL;
                RETURN NEW;
            END;
            $$;

            CREATE TRIGGER llm_usage_events_budget_capture
                AFTER INSERT OR UPDATE OF budget_subject_key ON llm_usage_events
                FOR EACH ROW EXECUTE FUNCTION capture_legacy_budget_write();
            CREATE TRIGGER persistence_outbox_budget_capture
                AFTER INSERT OR UPDATE OF usage_budget_subject_key ON persistence_outbox
                FOR EACH ROW EXECUTE FUNCTION capture_legacy_budget_write();
            """
        )
    )

    # Append-heavy relations are range-partitioned by their immutable UTC
    # period.  Composite keys keep every foreign key partition-aware.
    op.execute(
        sa.text(
            """
            CREATE TABLE budget_capacity_grants (
                period_start DATE NOT NULL,
                grant_id UUID NOT NULL DEFAULT gen_random_uuid(),
                counter_key TEXT NOT NULL,
                counter_generation BIGINT NOT NULL,
                policy_fingerprint TEXT NOT NULL,
                redis_epoch BIGINT NOT NULL,
                refill_id UUID NOT NULL,
                grant_sequence BIGINT NOT NULL,
                settlement_watermark BIGINT NOT NULL,
                capacity_usd NUMERIC(20, 8) NOT NULL,
                reclaimed_capacity_usd NUMERIC(20, 8) NOT NULL DEFAULT 0,
                proof_digest TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'issued',
                issued_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                expires_at TIMESTAMPTZ NOT NULL,
                applied_at TIMESTAMPTZ,
                reclaimed_at TIMESTAMPTZ,
                PRIMARY KEY (period_start, grant_id),
                CONSTRAINT budget_capacity_grants_balance_fkey
                    FOREIGN KEY (period_start, counter_key)
                    REFERENCES budget_monthly_balances(period_start, counter_key),
                CONSTRAINT budget_capacity_grants_identity_unique UNIQUE (
                    period_start, counter_key, counter_generation, redis_epoch, grant_sequence
                ),
                CONSTRAINT budget_capacity_grants_refill_unique UNIQUE (
                    period_start, counter_key, counter_generation, redis_epoch, refill_id
                ),
                CONSTRAINT budget_capacity_grants_proof_unique UNIQUE (period_start, proof_digest),
                CONSTRAINT budget_capacity_grants_check CHECK (
                    counter_generation > 0 AND redis_epoch > 0 AND grant_sequence > 0
                    AND settlement_watermark >= 0 AND capacity_usd >= 0
                    AND reclaimed_capacity_usd >= 0 AND reclaimed_capacity_usd <= capacity_usd
                    AND length(policy_fingerprint) = 64 AND length(proof_digest) = 64
                    AND state IN ('issued', 'applied', 'reclaimed', 'fenced')
                )
            ) PARTITION BY RANGE (period_start);

            CREATE INDEX budget_capacity_grants_recovery_idx ON budget_capacity_grants
                (period_start, state, expires_at, grant_id)
                WHERE state IN ('issued', 'applied');
            CREATE INDEX budget_capacity_grants_epoch_recovery_idx ON budget_capacity_grants
                (redis_epoch, period_start, grant_id)
                WHERE state IN ('issued', 'applied');

            CREATE TABLE budget_operations (
                period_start DATE NOT NULL,
                operation_id UUID NOT NULL DEFAULT gen_random_uuid(),
                event_key TEXT NOT NULL,
                tenant_shard_key TEXT NOT NULL,
                subject_key TEXT NOT NULL REFERENCES budget_subjects(subject_key),
                attribution_subject_key TEXT NOT NULL REFERENCES budget_subjects(subject_key),
                state TEXT NOT NULL DEFAULT 'planned',
                policy_id TEXT NOT NULL,
                policy_version BIGINT NOT NULL,
                policy_digest TEXT NOT NULL,
                pricing_version TEXT NOT NULL,
                redis_epoch BIGINT NOT NULL,
                reservation_token UUID NOT NULL,
                attempt_snapshot JSONB,
                reserved_cost_usd NUMERIC(20, 8) NOT NULL,
                actual_cost_usd NUMERIC(20, 8),
                actual_over_reserve BOOLEAN NOT NULL DEFAULT FALSE,
                outcome_certainty TEXT NOT NULL DEFAULT 'not_invoked',
                expires_at TIMESTAMPTZ NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                provider_started_at TIMESTAMPTZ,
                settled_at TIMESTAMPTZ,
                released_at TIMESTAMPTZ,
                PRIMARY KEY (period_start, operation_id),
                CONSTRAINT budget_operations_event_unique UNIQUE (period_start, event_key),
                CONSTRAINT budget_operations_reservation_unique UNIQUE (period_start, reservation_token),
                CONSTRAINT budget_operations_check CHECK (
                    length(tenant_shard_key) = 64 AND length(policy_digest) = 64
                    AND policy_id <> '' AND policy_id = btrim(policy_id) AND policy_version > 0
                    AND pricing_version <> '' AND pricing_version = btrim(pricing_version)
                    AND redis_epoch > 0 AND reserved_cost_usd >= 0
                    AND (attempt_snapshot IS NULL OR jsonb_typeof(attempt_snapshot) = 'object')
                    AND (actual_cost_usd IS NULL OR actual_cost_usd >= 0)
                    AND state IN ('planned', 'reserved', 'settled', 'proven_no_spend', 'recovery_required')
                    AND outcome_certainty IN ('not_invoked', 'billable', 'proven_no_spend', 'uncertain')
                )
            ) PARTITION BY RANGE (period_start);

            CREATE INDEX budget_operations_recovery_idx ON budget_operations
                (period_start, expires_at, operation_id)
                WHERE state IN ('planned', 'reserved', 'recovery_required');

            CREATE TABLE budget_operation_counters (
                period_start DATE NOT NULL,
                operation_id UUID NOT NULL,
                counter_key TEXT NOT NULL,
                counter_generation BIGINT NOT NULL,
                redis_epoch BIGINT NOT NULL,
                grant_sequence_watermark BIGINT NOT NULL,
                reservation_digest TEXT NOT NULL,
                reserved_cost_usd NUMERIC(20, 8) NOT NULL,
                actual_cost_usd NUMERIC(20, 8),
                PRIMARY KEY (period_start, operation_id, counter_key),
                CONSTRAINT budget_operation_counters_operation_fkey
                    FOREIGN KEY (period_start, operation_id)
                    REFERENCES budget_operations(period_start, operation_id) ON DELETE CASCADE,
                CONSTRAINT budget_operation_counters_balance_fkey
                    FOREIGN KEY (period_start, counter_key)
                    REFERENCES budget_monthly_balances(period_start, counter_key),
                CONSTRAINT budget_operation_counters_check CHECK (
                    length(counter_key) = 64 AND length(reservation_digest) = 64
                    AND counter_generation > 0 AND redis_epoch > 0 AND grant_sequence_watermark >= 0
                    AND reserved_cost_usd >= 0 AND (actual_cost_usd IS NULL OR actual_cost_usd >= 0)
                )
            ) PARTITION BY RANGE (period_start);

            CREATE INDEX budget_operation_counters_reconcile_idx ON budget_operation_counters
                (period_start, counter_key, counter_generation, operation_id);

            ALTER TABLE llm_usage_events
                ADD CONSTRAINT llm_usage_events_budget_operation_fkey
                FOREIGN KEY (budget_period_start, budget_operation_id)
                REFERENCES budget_operations(period_start, operation_id),
                ADD CONSTRAINT llm_usage_events_budget_operation_period_check
                CHECK (budget_operation_id IS NULL OR budget_period_start IS NOT NULL);

            CREATE TABLE budget_counter_events (
                period_start DATE NOT NULL,
                event_id UUID NOT NULL DEFAULT gen_random_uuid(),
                settlement_sequence BIGINT GENERATED ALWAYS AS IDENTITY,
                operation_id UUID NOT NULL,
                counter_key TEXT NOT NULL,
                redis_epoch BIGINT NOT NULL,
                counter_generation BIGINT NOT NULL,
                event_kind TEXT NOT NULL,
                reserved_cost_usd NUMERIC(20, 8) NOT NULL,
                actual_cost_usd NUMERIC(20, 8),
                redis_capacity_returned BOOLEAN NOT NULL DEFAULT FALSE,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY (period_start, event_id),
                CONSTRAINT budget_counter_events_allocation_fkey
                    FOREIGN KEY (period_start, operation_id, counter_key)
                    REFERENCES budget_operation_counters(period_start, operation_id, counter_key) ON DELETE CASCADE,
                CONSTRAINT budget_counter_events_identity_unique
                    UNIQUE (period_start, operation_id, counter_key, event_kind),
                CONSTRAINT budget_counter_events_check CHECK (
                    redis_epoch > 0 AND counter_generation > 0 AND reserved_cost_usd >= 0
                    AND (actual_cost_usd IS NULL OR actual_cost_usd >= 0)
                    AND event_kind IN ('reserved', 'settled', 'released', 'recovery_required', 'correction')
                )
            ) PARTITION BY RANGE (period_start);

            CREATE INDEX budget_counter_events_watermark_idx ON budget_counter_events
                (period_start, counter_key, counter_generation, settlement_sequence);

            CREATE TABLE usage_daily_rollups (
                usage_day DATE NOT NULL,
                rollup_schema TEXT NOT NULL,
                lineage_key TEXT NOT NULL REFERENCES budget_reporting_lineages(lineage_key),
                subject_key TEXT NOT NULL REFERENCES budget_subjects(subject_key),
                attribution_subject_key TEXT NOT NULL REFERENCES budget_subjects(subject_key),
                dimension_set_key TEXT NOT NULL REFERENCES budget_dimension_sets(dimension_set_key),
                total_cost_usd NUMERIC(20, 8) NOT NULL DEFAULT 0,
                embedding_cost_usd NUMERIC(20, 8) NOT NULL DEFAULT 0,
                input_tokens BIGINT NOT NULL DEFAULT 0,
                output_tokens BIGINT NOT NULL DEFAULT 0,
                cached_tokens BIGINT NOT NULL DEFAULT 0,
                cache_write_tokens BIGINT NOT NULL DEFAULT 0,
                reasoning_tokens BIGINT NOT NULL DEFAULT 0,
                request_count BIGINT NOT NULL DEFAULT 0,
                source_event_count BIGINT NOT NULL DEFAULT 0,
                source_cost_digest TEXT,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY (
                    usage_day, rollup_schema, lineage_key, subject_key,
                    attribution_subject_key, dimension_set_key
                ),
                CONSTRAINT usage_daily_rollups_values_check CHECK (
                    total_cost_usd >= 0 AND embedding_cost_usd >= 0
                    AND input_tokens >= 0 AND output_tokens >= 0 AND cached_tokens >= 0
                    AND cache_write_tokens >= 0 AND reasoning_tokens >= 0
                    AND request_count >= 0 AND source_event_count >= 0
                    AND (source_cost_digest IS NULL OR length(source_cost_digest) = 64)
                )
            ) PARTITION BY RANGE (usage_day);

            CREATE INDEX usage_daily_rollups_subject_day_idx ON usage_daily_rollups
                (subject_key, usage_day, rollup_schema, attribution_subject_key);
            CREATE INDEX usage_daily_rollups_attribution_day_idx ON usage_daily_rollups
                (attribution_subject_key, usage_day, rollup_schema, lineage_key);

            CREATE TABLE usage_rollup_events (
                usage_day DATE NOT NULL,
                usage_event_key TEXT NOT NULL,
                rollup_schema TEXT NOT NULL,
                dimension_set_key TEXT NOT NULL,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY (usage_day, usage_event_key, rollup_schema, dimension_set_key)
            ) PARTITION BY RANGE (usage_day);
            """
        )
    )

    # The helper is deterministic and creates only the current/next explicit
    # monthly partitions.  There is intentionally no DEFAULT partition: a
    # missing future partition fails closed instead of silently accumulating an
    # unbounded table.
    op.execute(
        sa.text(
            """
            CREATE OR REPLACE FUNCTION ensure_budget_period_partitions(target_month DATE)
            RETURNS VOID LANGUAGE plpgsql AS $$
            DECLARE
                month_start DATE := date_trunc('month', target_month)::date;
                month_end DATE := (month_start + INTERVAL '1 month')::date;
                suffix TEXT := to_char(month_start, 'YYYYMM');
            BEGIN
                IF target_month <> month_start THEN
                    RAISE EXCEPTION 'budget partition target must be the first UTC day of a month';
                END IF;
                EXECUTE format(
                    'CREATE TABLE IF NOT EXISTS %I PARTITION OF budget_capacity_grants FOR VALUES FROM (%L) TO (%L)',
                    'budget_capacity_grants_' || suffix, month_start, month_end
                );
                EXECUTE format(
                    'CREATE TABLE IF NOT EXISTS %I PARTITION OF budget_operations FOR VALUES FROM (%L) TO (%L)',
                    'budget_operations_' || suffix, month_start, month_end
                );
                EXECUTE format(
                    'CREATE TABLE IF NOT EXISTS %I PARTITION OF budget_operation_counters FOR VALUES FROM (%L) TO (%L)',
                    'budget_operation_counters_' || suffix, month_start, month_end
                );
                EXECUTE format(
                    'CREATE TABLE IF NOT EXISTS %I PARTITION OF budget_counter_events FOR VALUES FROM (%L) TO (%L)',
                    'budget_counter_events_' || suffix, month_start, month_end
                );
                EXECUTE format(
                    'CREATE TABLE IF NOT EXISTS %I PARTITION OF usage_daily_rollups FOR VALUES FROM (%L) TO (%L)',
                    'usage_daily_rollups_' || suffix, month_start, month_end
                );
                EXECUTE format(
                    'CREATE TABLE IF NOT EXISTS %I PARTITION OF usage_rollup_events FOR VALUES FROM (%L) TO (%L)',
                    'usage_rollup_events_' || suffix, month_start, month_end
                );
            END;
            $$;

            SELECT ensure_budget_period_partitions(date_trunc('month', CURRENT_TIMESTAMP AT TIME ZONE 'UTC')::date);
            SELECT ensure_budget_period_partitions(
                (date_trunc('month', CURRENT_TIMESTAMP AT TIME ZONE 'UTC') + INTERVAL '1 month')::date
            );
            """
        )
    )

    policy = _default_policy_document()
    canonical_policy = json.dumps(policy, sort_keys=True, separators=(",", ":"))
    policy_digest = hashlib.sha256(canonical_policy.encode()).hexdigest()
    op.execute(
        sa.text(
            """
            INSERT INTO budget_policy_versions (
                policy_id, version, policy_document, policy_digest
            ) VALUES (
                :policy_id, :version, CAST(:policy_document AS jsonb), :policy_digest
            ) ON CONFLICT (policy_id, version) DO NOTHING;
            """
        ).bindparams(
            policy_id=_DEFAULT_POLICY_ID,
            version=_DEFAULT_POLICY_VERSION,
            policy_document=canonical_policy,
            policy_digest=policy_digest,
        )
    )
    op.execute(
        sa.text(
            """
            INSERT INTO budget_policy_active (policy_id, active_version)
            VALUES (:policy_id, :version)
            ON CONFLICT (policy_id) DO NOTHING
            """
        ).bindparams(policy_id=_DEFAULT_POLICY_ID, version=_DEFAULT_POLICY_VERSION)
    )
    op.execute(
        sa.text(
            """
            INSERT INTO budget_redis_state (singleton_id, redis_epoch, state)
            VALUES (1, 1, 'recovering')
            ON CONFLICT (singleton_id) DO NOTHING
            """
        )
    )
    op.execute(
        sa.text(
            """
            INSERT INTO budget_schema_state (singleton_id, state, policy_digest)
            SELECT
                1,
                CASE
                    WHEN EXISTS (SELECT 1 FROM llm_usage_events LIMIT 1)
                      OR EXISTS (
                          SELECT 1 FROM persistence_outbox
                          WHERE handler = 'record_llm_usage'
                          LIMIT 1
                      )
                    THEN 'capture_ready'
                    ELSE 'active'
                END,
                :policy_digest
            ON CONFLICT (singleton_id) DO NOTHING
            """
        ).bindparams(policy_digest=policy_digest)
    )


def downgrade() -> None:
    raise RuntimeError(
        "0195_provider_extensible_budgets is forward-only; restore from backup rather than deleting financial data"
    )
