"""Retire unaccountable legacy receipts without weakening current accounting.

This is an explicit historical write-off, not reconciliation: preserve the full
outbox row in a tenant-local audit archive, but do not turn it into ledger spend.
Already recorded spend, policies, authorities and retained attempts are untouched.
Only legacy-format receipts present during this migration are eligible. Future
malformed/current receipts still block activation through the normal checks.
"""

from alembic import op

revision = "0230_archive_legacy_usage"
down_revision = "0229_user_admission_policy"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.execute("""
        CREATE TABLE IF NOT EXISTS legacy_usage_outbox_archive (
            id UUID PRIMARY KEY,
            archived_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            source_row JSONB NOT NULL
        )
    """)
    # Freeze the cohort and its attempt linkage while moving it. Lock timeout
    # aborts the transaction rather than racing a worker or waiting indefinitely.
    op.execute("LOCK TABLE persistence_outbox, provider_attempt_evidence IN SHARE ROW EXCLUSIVE MODE")
    op.execute("""
        WITH retired AS (
            DELETE FROM persistence_outbox o
            WHERE o.handler = 'record_llm_usage'
              AND jsonb_typeof(o.payload) = 'object'
              AND (NOT (o.payload ? 'accounting_contract_version')
                   OR o.payload->'accounting_contract_version' = '0'::jsonb)
              AND NOT (o.payload ?| ARRAY[
                  'charge_digest', 'billable_line_items', 'charge_source',
                  'charge_currency', 'charge_source_reference', 'provider_attempt_id'
              ])
              AND NOT EXISTS (
                  SELECT 1 FROM provider_attempt_evidence a
                  WHERE a.usage_event_key = o.usage_event_key
                     OR a.usage_event_key = o.payload->>'usage_event_key'
              )
            RETURNING o.*
        )
        INSERT INTO legacy_usage_outbox_archive (id, source_row)
        SELECT r.id, to_jsonb(r) FROM retired r
    """)
    # No ON CONFLICT: a conflicting archive must roll back the deletion too.
    op.execute("SET LOCAL lock_timeout = DEFAULT")
    op.execute("SET LOCAL statement_timeout = DEFAULT")


def downgrade() -> None:
    # Preserve the audit trail. Replaying written-off receipts would silently
    # change the agreed baseline and can double count after activation.
    pass
