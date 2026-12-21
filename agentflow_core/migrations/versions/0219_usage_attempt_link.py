"""Link new ledger deliveries to retained attempts without rewriting history.

The nullable link preserves pre-attempt/legacy events. An indexed lookup in the
insert trigger attaches matching attempts for every writer, including queued
deliveries from an older application. No new application round trip is needed.
The NOT VALID FK enforces new writes without scanning the historical ledger.
"""

from alembic import op

revision = "0219_usage_attempt_link"
down_revision = "0218_durable_attempt_evidence"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.execute("ALTER TABLE llm_usage_events ADD COLUMN IF NOT EXISTS provider_attempt_id UUID")
    op.execute("""
        DO $ddl$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid = 'llm_usage_events'::regclass
                  AND conname = 'llm_usage_events_provider_attempt_fk'
            ) THEN
                ALTER TABLE llm_usage_events ADD CONSTRAINT llm_usage_events_provider_attempt_fk
                FOREIGN KEY (provider_attempt_id) REFERENCES provider_attempt_evidence(attempt_id)
                ON DELETE RESTRICT NOT VALID;
            END IF;
        END;
        $ddl$
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION link_usage_provider_attempt() RETURNS trigger LANGUAGE plpgsql AS $fn$
        DECLARE
            retained_id UUID;
            retained_tenant TEXT;
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                IF NEW.provider_attempt_id IS DISTINCT FROM OLD.provider_attempt_id OR
                   (OLD.provider_attempt_id IS NOT NULL AND
                    (NEW.tenant_name IS DISTINCT FROM OLD.tenant_name OR
                     NEW.usage_event_key IS DISTINCT FROM OLD.usage_event_key)) THEN
                    RAISE EXCEPTION 'Usage attempt link is immutable' USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END IF;
            SELECT attempt_id, tenant_name INTO retained_id, retained_tenant
            FROM provider_attempt_evidence WHERE usage_event_key = NEW.usage_event_key;
            IF retained_id IS NULL THEN
                IF NEW.provider_attempt_id IS NOT NULL THEN
                    RAISE EXCEPTION 'Usage attempt identity mismatch' USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END IF;
            IF retained_tenant IS DISTINCT FROM NEW.tenant_name OR
               (NEW.provider_attempt_id IS NOT NULL AND NEW.provider_attempt_id <> retained_id) THEN
                RAISE EXCEPTION 'Usage attempt identity mismatch' USING ERRCODE = '23514';
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM provider_attempt_transitions
                WHERE attempt_id = retained_id AND phase IN ('settled', 'rejected')
                  AND payload->>'usage_event_digest' = NEW.usage_event_digest
            ) THEN
                RAISE EXCEPTION 'Usage requires the retained terminal outcome' USING ERRCODE = '23514';
            END IF;
            NEW.provider_attempt_id := retained_id;
            RETURN NEW;
        END;
        $fn$
    """)
    op.execute("DROP TRIGGER IF EXISTS llm_usage_events_attempt_link ON llm_usage_events")
    op.execute("""
        CREATE TRIGGER llm_usage_events_attempt_link BEFORE INSERT OR UPDATE ON llm_usage_events
        FOR EACH ROW EXECUTE FUNCTION link_usage_provider_attempt()
    """)


def downgrade() -> None:
    # Older application writers remain compatible. Preserve the audit link.
    pass
