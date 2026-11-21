"""Drop the durable knowledge-base creation-operation tables.

Knowledge bases are created only through the direct file and URL routes, which never read or write these tables:
``kb_creation_operations``, ``kb_creation_attempts``, ``kb_creation_transitions``, ``kb_creation_source_manifests``
and ``kb_creation_resource_ledger``. Their rows, and every ``kb_create`` batch job, existed only on deployments that
enabled ``KB_CREATION_OPERATIONS_ENABLED``.

Before the drop, ``kb_create`` batch jobs that are still queued or processing are failed, because no worker handles
that operation any more, and the seeded ``kb_creation_recovery`` scheduled job is deactivated, because its handler
is no longer registered. Deactivation keeps its run history, as migration 0199 does for retired jobs.

Downgrade recreates the five tables, their constraints and indexes, and the owner-immutability trigger as the
previous head left them, but empty: dropped operations, attempts, transitions, manifests and ledger rows are not
restored, failed ``kb_create`` jobs stay failed and ``kb_creation_recovery`` stays deactivated.

``backward_compatible = False``: the previous release reads ``kb_creation_operations`` when checking scope
references before an archive and exposes the creation-operation routes.

Revision ID: 0356_drop_kb_creation_operations
Revises: 0355_drop_managed_wiki_pages
Create Date: 2026-11-20
"""

from alembic import op
import sqlalchemy as sa

revision = "0356_drop_kb_creation_operations"
down_revision = "0355_drop_managed_wiki_pages"
branch_labels = None
depends_on = None
backward_compatible = False

_TABLES = (
    "kb_creation_resource_ledger",
    "kb_creation_source_manifests",
    "kb_creation_transitions",
    "kb_creation_attempts",
    "kb_creation_operations",
)


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            UPDATE batch_jobs
            SET status = 'failed',
                processed_items = total_items,
                error = 'Durable knowledge-base creation was removed; create the knowledge base again.',
                completed_at = now(),
                claim_token = NULL,
                claim_started_at = NULL,
                claim_owner_id = NULL,
                lease_expires_at = NULL,
                heartbeat_at = NULL
            WHERE metadata->>'operation' = 'kb_create'
              AND status IN ('queued', 'processing')
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE scheduled_jobs
            SET active = false, next_run_at = NULL, updated_at = now()
            WHERE job_type = 'kb_creation_recovery'
              AND active
            """
        )
    )
    for table in _TABLES:
        op.execute(sa.text(f"DROP TABLE IF EXISTS {table}"))
    op.execute(sa.text("DROP FUNCTION IF EXISTS reject_kb_creation_owner_change()"))


def downgrade() -> None:
    # Dropped rows are not restored; every table comes back empty.
    op.execute(
        sa.text(
            """
            CREATE TABLE kb_creation_operations (
                id UUID PRIMARY KEY,
                tenant_id VARCHAR(255) NOT NULL,
                target_kb_id UUID NOT NULL UNIQUE,
                name VARCHAR(255) NOT NULL,
                normalized_name VARCHAR(255) NOT NULL,
                source_type VARCHAR(32) NOT NULL,
                created_by_user_id VARCHAR(255) NOT NULL,
                idempotency_key VARCHAR(255) NOT NULL,
                request_fingerprint VARCHAR(64) NOT NULL,
                status VARCHAR(32) NOT NULL DEFAULT 'staging',
                terminal_intent VARCHAR(16),
                settings JSONB NOT NULL DEFAULT '{}'::jsonb,
                runtime_context JSONB NOT NULL DEFAULT '{}'::jsonb,
                retention_expires_at TIMESTAMPTZ,
                dismissed_at TIMESTAMPTZ,
                version INTEGER NOT NULL DEFAULT 1,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                owner_protocol_version INTEGER,
                owner_provider VARCHAR(64),
                owner_scope_type VARCHAR(64),
                owner_scope_id VARCHAR(255),
                CONSTRAINT uq_kb_creation_operation_idempotency UNIQUE (tenant_id, idempotency_key),
                CONSTRAINT ck_kb_creation_operations_status CHECK (
                    status IN ('staging','queued','processing','validating','publishing','ready',
                               'cleanup_pending','failed_clean','escalated','expired')
                ),
                CONSTRAINT ck_kb_creation_operations_terminal_intent CHECK (
                    terminal_intent IS NULL OR terminal_intent IN ('failed','cancelled')
                ),
                CONSTRAINT ck_kb_creation_operations_owner_intent_complete CHECK (
                    (owner_protocol_version IS NULL AND owner_provider IS NULL
                     AND owner_scope_type IS NULL AND owner_scope_id IS NULL)
                    OR (owner_protocol_version IS NOT NULL AND owner_protocol_version >= 1
                        AND owner_provider IS NOT NULL AND btrim(owner_provider) <> ''
                        AND owner_scope_type IS NOT NULL AND btrim(owner_scope_type) <> ''
                        AND owner_scope_id IS NOT NULL AND btrim(owner_scope_id) <> '')
                )
            );
            CREATE INDEX idx_kb_creation_operations_feed
                ON kb_creation_operations (tenant_id, dismissed_at, updated_at);
            CREATE INDEX idx_kb_creation_operations_owner_scope_feed
                ON kb_creation_operations
                (tenant_id, owner_provider, owner_scope_type, owner_scope_id, dismissed_at, updated_at);
            CREATE UNIQUE INDEX uq_kb_creation_operations_active_scoped_name
                ON kb_creation_operations (tenant_id, owner_provider, owner_scope_type, owner_scope_id, normalized_name)
                WHERE owner_provider IS NOT NULL AND dismissed_at IS NULL AND status NOT IN ('ready', 'expired');
            CREATE UNIQUE INDEX uq_kb_creation_operations_active_legacy_name
                ON kb_creation_operations (tenant_id, normalized_name)
                WHERE owner_provider IS NULL AND dismissed_at IS NULL AND status NOT IN ('ready', 'expired');

            CREATE TABLE kb_creation_attempts (
                id UUID PRIMARY KEY,
                operation_id UUID NOT NULL REFERENCES kb_creation_operations (id) ON DELETE CASCADE,
                number INTEGER NOT NULL,
                status VARCHAR(32) NOT NULL DEFAULT 'staging',
                stage VARCHAR(32) NOT NULL DEFAULT 'staging',
                progress_percent INTEGER NOT NULL DEFAULT 0,
                version INTEGER NOT NULL DEFAULT 1,
                lease_token VARCHAR(255),
                lease_expires_at TIMESTAMPTZ,
                heartbeat_at TIMESTAMPTZ,
                cancel_requested_at TIMESTAMPTZ,
                safe_error_category VARCHAR(64),
                safe_error_message VARCHAR(500),
                diagnostic_ref VARCHAR(255),
                cleanup_retry_count INTEGER NOT NULL DEFAULT 0,
                budget_counters JSONB NOT NULL DEFAULT '{}'::jsonb,
                checkpoint JSONB NOT NULL DEFAULT '{}'::jsonb,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                completed_at TIMESTAMPTZ,
                CONSTRAINT uq_kb_creation_attempt_number UNIQUE (operation_id, number),
                CONSTRAINT ck_kb_creation_attempt_progress CHECK (progress_percent BETWEEN 0 AND 100),
                CONSTRAINT ck_kb_creation_attempt_status CHECK (
                    status IN ('staging','queued','processing','validating','publishing','ready',
                               'cleanup_pending','failed_clean','escalated','expired')
                )
            );
            CREATE INDEX idx_kb_creation_attempts_recovery
                ON kb_creation_attempts (status, lease_expires_at, heartbeat_at);

            CREATE TABLE kb_creation_transitions (
                id BIGSERIAL PRIMARY KEY,
                operation_id UUID NOT NULL REFERENCES kb_creation_operations (id) ON DELETE CASCADE,
                attempt_id UUID NOT NULL REFERENCES kb_creation_attempts (id) ON DELETE CASCADE,
                from_status VARCHAR(32),
                to_status VARCHAR(32) NOT NULL,
                actor_type VARCHAR(16) NOT NULL,
                actor_id VARCHAR(255),
                correlation_id VARCHAR(255),
                expected_version INTEGER,
                result_version INTEGER NOT NULL,
                stage VARCHAR(32) NOT NULL,
                outcome_code VARCHAR(64),
                diagnostic_ref VARCHAR(255),
                action_idempotency_key VARCHAR(255),
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            CREATE INDEX idx_kb_creation_transitions_operation
                ON kb_creation_transitions (operation_id, created_at);
            CREATE UNIQUE INDEX uq_kb_creation_transition_action_key
                ON kb_creation_transitions (operation_id, action_idempotency_key)
                WHERE action_idempotency_key IS NOT NULL;

            CREATE TABLE kb_creation_source_manifests (
                id UUID PRIMARY KEY,
                operation_id UUID NOT NULL REFERENCES kb_creation_operations (id) ON DELETE CASCADE,
                source_type VARCHAR(32) NOT NULL,
                source_definition JSONB NOT NULL DEFAULT '{}'::jsonb,
                object_key VARCHAR(1000),
                checksum_sha256 VARCHAR(64),
                media_type VARCHAR(255),
                size_bytes BIGINT,
                finalized_at TIMESTAMPTZ,
                expires_at TIMESTAMPTZ,
                deleted_at TIMESTAMPTZ,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                CONSTRAINT ck_kb_creation_manifest_size CHECK (size_bytes IS NULL OR size_bytes >= 0)
            );
            CREATE INDEX idx_kb_creation_manifests_operation ON kb_creation_source_manifests (operation_id);

            CREATE TABLE kb_creation_resource_ledger (
                id UUID PRIMARY KEY,
                operation_id UUID NOT NULL REFERENCES kb_creation_operations (id) ON DELETE CASCADE,
                attempt_id UUID REFERENCES kb_creation_attempts (id) ON DELETE CASCADE,
                resource_type VARCHAR(32) NOT NULL,
                resource_key VARCHAR(1000) NOT NULL,
                ownership VARCHAR(16) NOT NULL DEFAULT 'generated',
                status VARCHAR(32) NOT NULL DEFAULT 'intended',
                cleanup_attempts INTEGER NOT NULL DEFAULT 0,
                last_error_category VARCHAR(64),
                verified_at TIMESTAMPTZ,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                upload_lease_token VARCHAR(64),
                upload_lease_expires_at TIMESTAMPTZ,
                CONSTRAINT uq_kb_creation_resource UNIQUE (operation_id, resource_type, resource_key),
                CONSTRAINT ck_kb_creation_resource_ownership CHECK (ownership IN ('input','generated')),
                CONSTRAINT ck_kb_creation_resource_status CHECK (
                    status IN ('intended','uploading','present','cleanup_pending','deleted','absent','failed')
                )
            );
            CREATE INDEX idx_kb_creation_resource_cleanup ON kb_creation_resource_ledger (status, updated_at);

            CREATE FUNCTION reject_kb_creation_owner_change()
            RETURNS trigger
            LANGUAGE plpgsql
            AS $$
            BEGIN
                IF ROW(
                        NEW.owner_protocol_version,
                        NEW.owner_provider,
                        NEW.owner_scope_type,
                        NEW.owner_scope_id
                   ) IS DISTINCT FROM ROW(
                        OLD.owner_protocol_version,
                        OLD.owner_provider,
                        OLD.owner_scope_type,
                        OLD.owner_scope_id
                   )
                THEN
                    RAISE EXCEPTION 'knowledge-base creation owner intent is immutable'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            $$;
            CREATE TRIGGER kb_creation_operations_owner_immutable
            BEFORE UPDATE OF owner_protocol_version, owner_provider, owner_scope_type, owner_scope_id
            ON kb_creation_operations
            FOR EACH ROW
            EXECUTE FUNCTION reject_kb_creation_owner_change();
            """
        )
    )
