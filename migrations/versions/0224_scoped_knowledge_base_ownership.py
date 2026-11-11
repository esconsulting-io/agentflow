"""Add immutable, explicit owner tuples for knowledge bases and creation operations.

The columns are nullable for the compatibility rollout. A null tuple means
"unclassified" only; it is never evidence that a KB is product-global. The
application must quarantine or classify legacy rows before strict reads are
enabled.
"""

from __future__ import annotations

import os

from alembic import op
import sqlalchemy as sa

revision = "0224_scoped_knowledge_base_ownership"
down_revision = "0227_funder_recovery_role"
branch_labels = None
depends_on = None
backward_compatible = False

_KB_OWNER_INDEX = "idx_knowledge_bases_owner_scope"
_OPERATION_OWNER_INDEX = "idx_kb_creation_operations_owner_scope_feed"


def _index_state(index_name: str) -> dict[str, object] | None:
    row = (
        op.get_bind()
        .execute(
            sa.text(
                """
                SELECT table_relation.relname AS table_name,
                       access_method.amname AS access_method,
                       metadata.indisvalid AS is_valid,
                       metadata.indisready AS is_ready,
                       metadata.indisunique AS is_unique,
                       metadata.indnkeyatts AS key_count,
                       ARRAY(
                           SELECT pg_get_indexdef(metadata.indexrelid, position, true)
                           FROM generate_series(1, metadata.indnkeyatts) AS position
                           ORDER BY position
                       ) AS keys
                FROM pg_index AS metadata
                JOIN pg_class AS index_relation ON index_relation.oid = metadata.indexrelid
                JOIN pg_namespace AS namespace ON namespace.oid = index_relation.relnamespace
                JOIN pg_class AS table_relation ON table_relation.oid = metadata.indrelid
                JOIN pg_am AS access_method ON access_method.oid = index_relation.relam
                WHERE namespace.nspname = current_schema()
                  AND index_relation.relname = :index_name
                """
            ),
            {"index_name": index_name},
        )
        .mappings()
        .one_or_none()
    )
    return dict(row) if row is not None else None


def _ensure_index(index_name: str, table_name: str, columns: tuple[str, ...]) -> None:
    state = _index_state(index_name)
    exact = state is not None and (
        state["table_name"] == table_name
        and state["access_method"] == "btree"
        and state["is_valid"] is True
        and state["is_ready"] is True
        and state["is_unique"] is False
        and state["key_count"] == len(columns)
        and tuple(state["keys"]) == columns
    )
    if exact:
        return
    if state is not None:
        op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {index_name}"))
    op.execute(sa.text(f"CREATE INDEX CONCURRENTLY {index_name} ON {table_name} ({', '.join(columns)})"))


def _create_owner_indexes() -> None:
    _ensure_index(
        _KB_OWNER_INDEX,
        "knowledge_bases",
        ("owner_provider", "owner_scope_type", "owner_scope_id", "is_active"),
    )
    _ensure_index(
        _OPERATION_OWNER_INDEX,
        "kb_creation_operations",
        (
            "tenant_id",
            "owner_provider",
            "owner_scope_type",
            "owner_scope_id",
            "dismissed_at",
            "updated_at",
        ),
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.execute(
        """
        ALTER TABLE knowledge_bases
            ADD COLUMN IF NOT EXISTS owner_provider VARCHAR(64),
            ADD COLUMN IF NOT EXISTS owner_scope_type VARCHAR(64),
            ADD COLUMN IF NOT EXISTS owner_scope_id VARCHAR(255),
            ADD COLUMN IF NOT EXISTS owner_classification_receipt JSONB,
            ADD COLUMN IF NOT EXISTS owner_quarantine_receipt JSONB;

        ALTER TABLE kb_creation_operations
            ADD COLUMN IF NOT EXISTS owner_protocol_version INTEGER,
            ADD COLUMN IF NOT EXISTS owner_provider VARCHAR(64),
            ADD COLUMN IF NOT EXISTS owner_scope_type VARCHAR(64),
            ADD COLUMN IF NOT EXISTS owner_scope_id VARCHAR(255);
        """
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'ck_knowledge_bases_owner_scope_complete'
                  AND conrelid = 'knowledge_bases'::regclass
            ) THEN
                ALTER TABLE knowledge_bases
                    ADD CONSTRAINT ck_knowledge_bases_owner_scope_complete
                    CHECK (
                        (owner_provider IS NULL AND owner_scope_type IS NULL AND owner_scope_id IS NULL)
                        OR
                        (owner_provider IS NOT NULL AND btrim(owner_provider) <> ''
                         AND owner_scope_type IS NOT NULL AND btrim(owner_scope_type) <> ''
                         AND owner_scope_id IS NOT NULL AND btrim(owner_scope_id) <> '')
                    ) NOT VALID;
            END IF;

            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'ck_kb_creation_operations_owner_intent_complete'
                  AND conrelid = 'kb_creation_operations'::regclass
            ) THEN
                ALTER TABLE kb_creation_operations
                    ADD CONSTRAINT ck_kb_creation_operations_owner_intent_complete
                    CHECK (
                        (owner_protocol_version IS NULL AND owner_provider IS NULL
                         AND owner_scope_type IS NULL AND owner_scope_id IS NULL)
                        OR
                        (owner_protocol_version IS NOT NULL AND owner_protocol_version >= 1
                         AND owner_provider IS NOT NULL AND btrim(owner_provider) <> ''
                         AND owner_scope_type IS NOT NULL AND btrim(owner_scope_type) <> ''
                         AND owner_scope_id IS NOT NULL AND btrim(owner_scope_id) <> '')
                    ) NOT VALID;
            END IF;
        END $$;
        """
    )
    # Existing rows contain only complete null tuples, so tuple validation is
    # safe now. Active-owner completeness is a later rollout gate after the
    # reviewed inventory/backfill has reached zero unknowns.
    op.execute(
        """
        ALTER TABLE knowledge_bases
            VALIDATE CONSTRAINT ck_knowledge_bases_owner_scope_complete;
        ALTER TABLE kb_creation_operations
            VALIDATE CONSTRAINT ck_kb_creation_operations_owner_intent_complete;
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION reject_knowledge_base_owner_change()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF OLD.owner_provider IS NOT NULL
               AND ROW(NEW.owner_provider, NEW.owner_scope_type, NEW.owner_scope_id)
                   IS DISTINCT FROM
                   ROW(OLD.owner_provider, OLD.owner_scope_type, OLD.owner_scope_id)
            THEN
                RAISE EXCEPTION 'knowledge-base owner scope is immutable'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$;

        DROP TRIGGER IF EXISTS knowledge_bases_owner_immutable
            ON knowledge_bases;
        CREATE TRIGGER knowledge_bases_owner_immutable
        BEFORE UPDATE OF owner_provider, owner_scope_type, owner_scope_id
        ON knowledge_bases
        FOR EACH ROW
        EXECUTE FUNCTION reject_knowledge_base_owner_change();

        CREATE OR REPLACE FUNCTION reject_kb_creation_owner_change()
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

        DROP TRIGGER IF EXISTS kb_creation_operations_owner_immutable
            ON kb_creation_operations;
        CREATE TRIGGER kb_creation_operations_owner_immutable
        BEFORE UPDATE OF owner_protocol_version, owner_provider, owner_scope_type, owner_scope_id
        ON kb_creation_operations
        FOR EACH ROW
        EXECUTE FUNCTION reject_kb_creation_owner_change();

        CREATE OR REPLACE FUNCTION enforce_knowledge_base_quarantine()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF OLD.owner_classification_receipt IS NOT NULL
               AND NEW.owner_classification_receipt IS DISTINCT FROM OLD.owner_classification_receipt
            THEN
                RAISE EXCEPTION 'knowledge-base classification receipt is immutable'
                    USING ERRCODE = '23514';
            END IF;
            IF OLD.owner_quarantine_receipt IS NOT NULL
               AND NEW.owner_quarantine_receipt IS DISTINCT FROM OLD.owner_quarantine_receipt
            THEN
                RAISE EXCEPTION 'knowledge-base quarantine receipt is immutable'
                    USING ERRCODE = '23514';
            END IF;
            IF NEW.owner_provider IS NULL THEN
                IF NEW.owner_quarantine_receipt IS NOT NULL AND (
                    NEW.available
                    OR COALESCE(jsonb_typeof(NEW.owner_quarantine_receipt), '') <> 'object'
                    OR COALESCE(
                        jsonb_typeof(NEW.owner_quarantine_receipt->'manifest_digest'), ''
                    ) <> 'string'
                    OR NEW.owner_quarantine_receipt->>'manifest_digest' !~ '^[0-9a-f]{64}$'
                    OR COALESCE(
                        jsonb_typeof(NEW.owner_quarantine_receipt->'reviewed_by'), ''
                    ) <> 'string'
                    OR btrim(NEW.owner_quarantine_receipt->>'reviewed_by') = ''
                    OR COALESCE(
                        jsonb_typeof(NEW.owner_quarantine_receipt->'change_id'), ''
                    ) <> 'string'
                    OR btrim(NEW.owner_quarantine_receipt->>'change_id') = ''
                    OR COALESCE(
                        jsonb_typeof(NEW.owner_quarantine_receipt->'evidence'), ''
                    ) <> 'string'
                    OR btrim(NEW.owner_quarantine_receipt->>'evidence') = ''
                    OR COALESCE(
                        jsonb_typeof(NEW.owner_quarantine_receipt->'reason'), ''
                    ) <> 'string'
                    OR btrim(NEW.owner_quarantine_receipt->>'reason') = ''
                ) THEN
                    IF NEW.available THEN
                        RAISE EXCEPTION 'ownerless knowledge-base quarantine prevents enablement'
                            USING ERRCODE = 'P0001',
                                  CONSTRAINT = 'knowledge_base_quarantine_enablement';
                    END IF;
                    RAISE EXCEPTION 'ownerless knowledge-base quarantine receipt is invalid'
                        USING ERRCODE = '23514';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$;

        DROP TRIGGER IF EXISTS knowledge_bases_quarantine_enforced
            ON knowledge_bases;
        CREATE TRIGGER knowledge_bases_quarantine_enforced
        BEFORE UPDATE OF available, owner_provider, owner_scope_type, owner_scope_id,
                         owner_classification_receipt, owner_quarantine_receipt
        ON knowledge_bases
        FOR EACH ROW
        EXECUTE FUNCTION enforce_knowledge_base_quarantine();
        """
    )
    # These tables can be large in established tenants. Build lookup indexes
    # without taking a write-blocking table lock.
    with op.get_context().autocommit_block():
        _create_owner_indexes()


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.execute("LOCK TABLE knowledge_bases, kb_creation_operations IN ACCESS EXCLUSIVE MODE")
    protected_rows = (
        op.get_bind()
        .execute(
            sa.text(
                """
            SELECT
                EXISTS (
                    SELECT 1 FROM knowledge_bases
                    WHERE owner_provider IS NOT NULL
                       OR owner_classification_receipt IS NOT NULL
                       OR owner_quarantine_receipt IS NOT NULL
                )
                OR EXISTS (
                    SELECT 1 FROM kb_creation_operations
                    WHERE owner_protocol_version IS NOT NULL OR owner_provider IS NOT NULL
                )
            """
            )
        )
        .scalar_one()
    )
    if protected_rows and os.environ.get("ALLOW_DESTRUCTIVE_KB_OWNER_DOWNGRADE") != "1":
        raise RuntimeError(
            "refusing to discard classified knowledge-base ownership; "
            "set ALLOW_DESTRUCTIVE_KB_OWNER_DOWNGRADE=1 only for an approved destructive rollback"
        )
    op.execute(
        """
        DROP TRIGGER IF EXISTS kb_creation_operations_owner_immutable
            ON kb_creation_operations;
        DROP FUNCTION IF EXISTS reject_kb_creation_owner_change();
        DROP TRIGGER IF EXISTS knowledge_bases_quarantine_enforced
            ON knowledge_bases;
        DROP FUNCTION IF EXISTS enforce_knowledge_base_quarantine();
        DROP TRIGGER IF EXISTS knowledge_bases_owner_immutable
            ON knowledge_bases;
        DROP FUNCTION IF EXISTS reject_knowledge_base_owner_change();

        ALTER TABLE kb_creation_operations
            DROP CONSTRAINT IF EXISTS ck_kb_creation_operations_owner_intent_complete,
            DROP COLUMN IF EXISTS owner_scope_id,
            DROP COLUMN IF EXISTS owner_scope_type,
            DROP COLUMN IF EXISTS owner_provider,
            DROP COLUMN IF EXISTS owner_protocol_version;

        ALTER TABLE knowledge_bases
            DROP CONSTRAINT IF EXISTS ck_knowledge_bases_owner_scope_complete,
            DROP COLUMN IF EXISTS owner_quarantine_receipt,
            DROP COLUMN IF EXISTS owner_classification_receipt,
            DROP COLUMN IF EXISTS owner_scope_id,
            DROP COLUMN IF EXISTS owner_scope_type,
            DROP COLUMN IF EXISTS owner_provider;
        """
    )
