"""Archive obsolete stale estimates superseded by a durable zero-cost outcome.

The retired pre-attempt recovery producer could enqueue a ceiling after a zero
outcome was already recorded. The immutable writer parked that conflict forever,
which now prevents initial budget enrollment. This is an audited historical
write-off of the synthetic estimate, not acceptance of a conflicting receipt.
Neither ledger outcomes nor retained attempts nor budget state are changed.
"""

from alembic import op
import sqlalchemy as sa

revision = "0235_legacy_estimate_conflicts"
down_revision = "0232_budget_lookup_indexes"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    bind = op.get_bind()
    # The table is also the fixed-cohort marker, including on an empty tenant.
    # Downgrade/re-upgrade must never sweep subsequently created records.
    if bind.scalar(sa.text("SELECT to_regclass('legacy_estimate_conflict_archive')")) is not None:
        return
    lock_timeout = bind.scalar(sa.text("SHOW lock_timeout"))
    statement_timeout = bind.scalar(sa.text("SHOW statement_timeout"))
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.execute("""
        LOCK TABLE persistence_outbox, provider_attempt_evidence, llm_usage_events
        IN SHARE ROW EXCLUSIVE MODE
    """)
    op.execute("""
        CREATE TABLE legacy_estimate_conflict_archive (
            id UUID PRIMARY KEY,
            archived_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            source_row JSONB NOT NULL,
            durable_row JSONB NOT NULL
        )
    """)
    op.execute("""
        WITH retired AS (
            DELETE FROM persistence_outbox o USING llm_usage_events u
            WHERE o.handler = 'record_llm_usage'
              AND jsonb_typeof(o.payload) = 'object'
              AND o.payload->'accounting_contract_version' = '1'::jsonb
              AND o.payload->'success' = 'false'::jsonb
              AND o.payload->>'error_type' = 'ProviderDispatchAttemptStale'
              AND o.payload->>'charge_source' = 'estimated_ceiling'
              AND o.payload->>'charge_currency' = 'USD'
              AND o.payload->>'charge_source_reference' = 'budget_reservation:' || u.usage_event_key
              AND o.payload->'metadata'->>'provider_dispatch_phase' = 'dispatchable'
              AND NOT (o.payload ? 'provider_attempt_id')
              AND o.attempts > 0 AND o.next_retry_at = 'infinity'::timestamptz
              AND o.last_error = 'terminal: usage_event_key ''' || u.usage_event_key
                  || ''' is already bound to another outcome'
              AND u.usage_event_key = o.payload->>'usage_event_key'
              AND u.tenant_name = o.payload->>'tenant_name'
              AND (o.usage_event_key IS NULL OR o.usage_event_key = u.usage_event_key)
              AND (o.usage_tenant_name IS NULL OR o.usage_tenant_name = u.tenant_name)
              AND u.accounting_contract_version = 1
              AND u.success = false AND u.total_cost_usd = 0
              AND u.charge_digest IS NULL AND u.charge_source IS NULL
              AND u.provider_attempt_id IS NULL
              AND NOT EXISTS (
                  SELECT 1 FROM provider_attempt_evidence a WHERE a.usage_event_key = u.usage_event_key
              )
            RETURNING o.id, to_jsonb(o) AS source_row, to_jsonb(u) AS durable_row
        )
        INSERT INTO legacy_estimate_conflict_archive (id, source_row, durable_row)
        SELECT id, source_row, durable_row FROM retired
    """)
    # A current attempt always has retained evidence; the no-attempt predicate
    # excludes both bound and not-yet-bound new attempts. Locks prevent races.
    op.execute("""
        CREATE TRIGGER legacy_estimate_conflict_archive_immutable
        BEFORE INSERT OR UPDATE OR DELETE ON legacy_estimate_conflict_archive
        FOR EACH ROW EXECUTE FUNCTION reject_provider_attempt_transition_mutation()
    """)
    bind.execute(sa.text("SELECT set_config('lock_timeout', :value, true)"), {"value": lock_timeout})
    bind.execute(sa.text("SELECT set_config('statement_timeout', :value, true)"), {"value": statement_timeout})


def downgrade() -> None:
    # Retain the audit and fixed cohort. Replaying a rejected synthetic estimate
    # would re-block enrollment and change the accepted historical baseline.
    pass
