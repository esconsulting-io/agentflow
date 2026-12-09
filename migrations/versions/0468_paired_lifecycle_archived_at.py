"""Expand: ``archived_at`` becomes the one lifecycle column of the paired-flag tables (CQ-093, DATA-5).

``llm_configurations`` and ``custom_api_integrations`` spelled soft delete as ``is_active`` + ``deleted_at``, and
``slack_installations`` as ``is_enabled`` + ``disabled_at``. 0467 made each pair agree. This expand step adds
``archived_at timestamptz`` (NULL = live), backfills it from the timestamp, and installs one BEFORE INSERT OR UPDATE
trigger per table that keeps the legacy pair derived from it:

- a writer that sets ``archived_at`` (this release) wins; the legacy timestamp and flag are derived from it;
- a writer that leaves ``archived_at`` alone but changes the legacy timestamp or flag (the previous release during a
  rolling deploy) moves ``archived_at`` to match.

The trigger keeps each legacy pair in agreement on every write, so it replaces the 0467 CHECKs (which the ORM no
longer maps and so cannot own). The application no longer maps the legacy columns. A later contract revision drops
them, their indexes and these triggers once no serving release reads them. ``llm_configurations.deleted_at`` is a
naive UTC timestamp, so it converts with ``AT TIME ZONE 'UTC'``. The 0467 ``llm_configurations_derive_is_active``
trigger is replaced by the sync trigger here.

Revision ID: 0468_paired_lifecycle_archived_at
Revises: 0467_lifecycle_flag_agreement
Create Date: 2026-12-08
"""

from __future__ import annotations

from alembic import op

revision = "0468_paired_lifecycle_archived_at"
down_revision = "0460_mcp_timestamptz"
branch_labels = None
depends_on = None
backward_compatible = True

# (table, legacy flag, legacy timestamp, legacy timestamp -> timestamptz, timestamptz -> legacy timestamp)
_TABLES = (
    (
        "llm_configurations",
        "is_active",
        "deleted_at",
        "({value} AT TIME ZONE 'UTC')",
        "({value} AT TIME ZONE 'UTC')",
    ),
    ("custom_api_integrations", "is_active", "deleted_at", "{value}", "{value}"),
    ("slack_installations", "is_enabled", "disabled_at", "{value}", "{value}"),
)
_LEGACY_LLM_TRIGGER = "llm_configurations_derive_is_active"
# 0467's agreement CHECKs: (table, constraint, predicate). The sync triggers enforce the same agreement.
_AGREEMENT_CHECKS = (
    ("llm_configurations", "ck_llm_configurations_active_not_deleted", "is_active = (deleted_at IS NULL)"),
    ("custom_api_integrations", "ck_custom_api_integrations_active_not_deleted", "is_active = (deleted_at IS NULL)"),
    ("slack_installations", "ck_slack_installations_enabled_not_disabled", "is_enabled = (disabled_at IS NULL)"),
)


def _function(table: str) -> str:
    return f"{table}_sync_archived_at"


def upgrade() -> None:
    op.execute(f"DROP TRIGGER IF EXISTS {_LEGACY_LLM_TRIGGER} ON llm_configurations")
    op.execute(f"DROP FUNCTION IF EXISTS {_LEGACY_LLM_TRIGGER}()")
    for table, flag, stamp, to_aware, to_legacy in _TABLES:
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS archived_at timestamptz")
        op.execute(
            f"UPDATE {table} SET archived_at = {to_aware.format(value=stamp)} "
            f"WHERE archived_at IS NULL AND {stamp} IS NOT NULL"
        )
        op.execute(
            f"""
            CREATE OR REPLACE FUNCTION {_function(table)}() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP = 'INSERT' THEN
                    IF NEW.archived_at IS NULL AND NEW.{stamp} IS NOT NULL THEN
                        NEW.archived_at := {to_aware.format(value=f"NEW.{stamp}")};
                    END IF;
                ELSIF NEW.archived_at IS NOT DISTINCT FROM OLD.archived_at THEN
                    IF NEW.{stamp} IS DISTINCT FROM OLD.{stamp} THEN
                        NEW.archived_at := {to_aware.format(value=f"NEW.{stamp}")};
                    ELSIF NEW.{flag} IS DISTINCT FROM OLD.{flag} THEN
                        NEW.archived_at := CASE WHEN NEW.{flag} THEN NULL ELSE now() END;
                    END IF;
                END IF;
                NEW.{stamp} := {to_legacy.format(value="NEW.archived_at")};
                NEW.{flag} := NEW.archived_at IS NULL;
                RETURN NEW;
            END;
            $$
            """
        )
        op.execute(f"DROP TRIGGER IF EXISTS {_function(table)} ON {table}")
        op.execute(
            f"CREATE TRIGGER {_function(table)} BEFORE INSERT OR UPDATE ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION {_function(table)}()"
        )
    for table, constraint, _predicate in _AGREEMENT_CHECKS:
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {constraint}")


def downgrade() -> None:
    for table, constraint, predicate in _AGREEMENT_CHECKS:
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {constraint}")
        op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {constraint} CHECK ({predicate})")
    for table, _flag, _stamp, _to_aware, _to_legacy in _TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS {_function(table)} ON {table}")
        op.execute(f"DROP FUNCTION IF EXISTS {_function(table)}()")
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS archived_at")
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION {_LEGACY_LLM_TRIGGER}() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            NEW.is_active := NEW.deleted_at IS NULL;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        f"CREATE TRIGGER {_LEGACY_LLM_TRIGGER} BEFORE INSERT OR UPDATE ON llm_configurations "
        f"FOR EACH ROW EXECUTE FUNCTION {_LEGACY_LLM_TRIGGER}()"
    )
