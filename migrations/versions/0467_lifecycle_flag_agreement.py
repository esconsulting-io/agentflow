"""Make paired lifecycle flags agree: a boolean flag must equal ``<timestamp> IS NULL`` (CQ-093, DATA-5).

Three tables spell one lifecycle state twice:

- ``llm_configurations``: ``is_active`` and ``deleted_at``. Deleting a configuration set ``deleted_at`` but left
  ``is_active = true``, so readers had to test both.
- ``custom_api_integrations``: ``is_active`` and ``deleted_at`` (always written together).
- ``slack_installations``: ``is_enabled`` and ``disabled_at`` (always written together).

The timestamp is the source of truth. This migration rewrites contradictory rows to agree with it (a deleted row is
inactive; an undeleted inactive row is stamped deleted at its last update), then adds
``CHECK (<flag> = (<timestamp> IS NULL))`` NOT VALID and validates it under the weaker validation lock.

``llm_configurations`` also gets a BEFORE INSERT OR UPDATE trigger that derives ``is_active`` from ``deleted_at``,
so a pod still running the previous release (whose delete path does not clear ``is_active``) keeps working during a
rolling deploy. The trigger is the expand half of dropping ``is_active``; the column stays for the wire shape.

Revision ID: 0467_lifecycle_flag_agreement
Revises: 0457_memory_controls
Create Date: 2026-12-08
"""

from __future__ import annotations

from alembic import op

revision = "0467_lifecycle_flag_agreement"
down_revision = "0475_json_columns_to_jsonb"
branch_labels = None
depends_on = None
backward_compatible = True

# (table, flag, timestamp, constraint)
_PAIRS = (
    ("llm_configurations", "is_active", "deleted_at", "ck_llm_configurations_active_not_deleted"),
    ("custom_api_integrations", "is_active", "deleted_at", "ck_custom_api_integrations_active_not_deleted"),
    ("slack_installations", "is_enabled", "disabled_at", "ck_slack_installations_enabled_not_disabled"),
)
_TRIGGER_FUNCTION = "llm_configurations_derive_is_active"
_TRIGGER = "llm_configurations_derive_is_active"


def upgrade() -> None:
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION {_TRIGGER_FUNCTION}() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            NEW.is_active := NEW.deleted_at IS NULL;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(f"DROP TRIGGER IF EXISTS {_TRIGGER} ON llm_configurations")
    op.execute(
        f"""
        CREATE TRIGGER {_TRIGGER} BEFORE INSERT OR UPDATE ON llm_configurations
        FOR EACH ROW EXECUTE FUNCTION {_TRIGGER_FUNCTION}()
        """
    )
    for table, flag, stamp, constraint in _PAIRS:
        # The timestamp wins. A row flagged off but never stamped is treated as retired at its last update.
        op.execute(f"UPDATE {table} SET {flag} = false WHERE {stamp} IS NOT NULL AND {flag}")
        op.execute(f"UPDATE {table} SET {stamp} = coalesce(updated_at, now()) WHERE {stamp} IS NULL AND NOT {flag}")
        op.execute(
            f"""
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM pg_constraint AS c
                    JOIN pg_class AS r ON r.oid = c.conrelid
                    JOIN pg_namespace AS n ON n.oid = r.relnamespace
                    WHERE n.nspname = current_schema() AND r.relname = '{table}' AND c.conname = '{constraint}'
                ) THEN
                    ALTER TABLE {table} ADD CONSTRAINT {constraint} CHECK ({flag} = ({stamp} IS NULL)) NOT VALID;
                END IF;
            END $$;
            """
        )
    # Leaving the transaction commits the brief ACCESS EXCLUSIVE DDL above; validation then scans under
    # SHARE UPDATE EXCLUSIVE, so writers are not blocked for the historical scan.
    with op.get_context().autocommit_block():
        for table, _flag, _stamp, constraint in _PAIRS:
            op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {constraint}")


def downgrade() -> None:
    # The row rewrite is not reversed: the agreed values are valid under the previous release too.
    for table, _flag, _stamp, constraint in _PAIRS:
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {constraint}")
    op.execute(f"DROP TRIGGER IF EXISTS {_TRIGGER} ON llm_configurations")
    op.execute(f"DROP FUNCTION IF EXISTS {_TRIGGER_FUNCTION}()")
