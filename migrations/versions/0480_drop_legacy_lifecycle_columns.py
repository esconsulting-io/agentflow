"""Contract: drop the legacy lifecycle pairs that 0468 kept derived from ``archived_at`` (CQ-093, DATA-5, DATA-2).

0468 made ``archived_at`` (NULL = live) the one lifecycle column of ``llm_configurations``,
``custom_api_integrations`` and ``slack_installations``, and installed a ``{table}_sync_archived_at`` trigger that kept
the legacy pair (``is_active`` + ``deleted_at``, or ``is_enabled`` + ``disabled_at``) derived from it for the previous
release. Nothing reads or writes the pairs any more, so this revision drops the six columns, their indexes and the
triggers:

- The upgrade first checks that every row's legacy pair still mirrors ``archived_at`` and stops with a named error
  otherwise, so no lifecycle state that ``archived_at`` lacks is discarded.
- The two partial unique indexes keyed on the legacy pair are rebuilt (concurrently, under new names) on
  ``archived_at IS NULL`` before the old ones are dropped: one live configuration per provider, one live custom API
  integration per slug. The live set is the same rows, so uniqueness holds throughout.
- ``llm_configurations.deleted_at`` was the last naive timestamp of the catalog tables (DATA-2).

The downgrade restores the six columns filled from ``archived_at``, the 0468 sync triggers and the old indexes.

``backward_compatible = False``: the previous release maps the legacy columns, so its selects name them.

Revision ID: 0480_drop_legacy_lifecycle_columns
Revises: 0472_drop_tenant_month_spend
Create Date: 2026-12-09
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

from migrations.online_index_v1 import create_index_concurrently, drop_index_concurrently

revision = "0480_drop_legacy_lifecycle_columns"
down_revision = "0472_drop_tenant_month_spend"
branch_labels = None
depends_on = None
backward_compatible = False

# (table, legacy flag, legacy timestamp, legacy timestamp type, legacy timestamp -> timestamptz,
#  timestamptz -> legacy timestamp). Same shapes as 0468.
_TABLES = (
    (
        "llm_configurations",
        "is_active",
        "deleted_at",
        "timestamp",
        "({value} AT TIME ZONE 'UTC')",
        "({value} AT TIME ZONE 'UTC')",
    ),
    ("custom_api_integrations", "is_active", "deleted_at", "timestamptz", "{value}", "{value}"),
    ("slack_installations", "is_enabled", "disabled_at", "timestamptz", "{value}", "{value}"),
)
# Plain indexes on a legacy column: (name, CREATE statement for the downgrade).
_LEGACY_INDEXES = (
    ("ix_llm_configs_active", "CREATE INDEX CONCURRENTLY ix_llm_configs_active ON llm_configurations (is_active)"),
    ("ix_llm_configs_deleted", "CREATE INDEX CONCURRENTLY ix_llm_configs_deleted ON llm_configurations (deleted_at)"),
    (
        "idx_slack_installations_enabled",
        "CREATE INDEX CONCURRENTLY idx_slack_installations_enabled ON slack_installations (is_enabled)",
    ),
    (
        "ix_custom_api_integrations_active",
        "CREATE INDEX CONCURRENTLY ix_custom_api_integrations_active ON custom_api_integrations (is_active)",
    ),
)
# Partial unique indexes: (old name, old DDL, new name, new DDL).
_LIVE_UNIQUE_INDEXES = (
    (
        "uq_llm_configs_active_provider",
        "CREATE UNIQUE INDEX CONCURRENTLY uq_llm_configs_active_provider ON llm_configurations (lower(provider)) "
        "WHERE deleted_at IS NULL AND is_active IS TRUE",
        "uq_llm_configs_live_provider",
        "CREATE UNIQUE INDEX CONCURRENTLY uq_llm_configs_live_provider ON llm_configurations (lower(provider)) "
        "WHERE archived_at IS NULL",
    ),
    (
        "uq_custom_api_integrations_active_slug",
        "CREATE UNIQUE INDEX CONCURRENTLY uq_custom_api_integrations_active_slug ON custom_api_integrations (slug) "
        "WHERE deleted_at IS NULL",
        "uq_custom_api_integrations_live_slug",
        "CREATE UNIQUE INDEX CONCURRENTLY uq_custom_api_integrations_live_slug ON custom_api_integrations (slug) "
        "WHERE archived_at IS NULL",
    ),
)


def _function(table: str) -> str:
    return f"{table}_sync_archived_at"


def _require_mirrored_lifecycle() -> None:
    """Stop if any row's legacy pair records lifecycle state that ``archived_at`` does not."""
    connection = op.get_bind()
    for table, flag, stamp, _stamp_type, to_aware, _to_legacy in _TABLES:
        drifted = connection.execute(
            sa.text(
                f"SELECT count(*) FROM {table} "
                f"WHERE {flag} IS DISTINCT FROM (archived_at IS NULL) "
                f"OR {to_aware.format(value=stamp)} IS DISTINCT FROM archived_at"
            )
        ).scalar_one()
        if drifted:
            raise RuntimeError(
                f"{table} has {drifted} row(s) whose {flag}/{stamp} disagree with archived_at; "
                "reconcile them (archived_at is authoritative) before dropping the legacy columns"
            )


def upgrade() -> None:
    _require_mirrored_lifecycle()
    for table, _flag, _stamp, _stamp_type, _to_aware, _to_legacy in _TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS {_function(table)} ON {table}")
        op.execute(f"DROP FUNCTION IF EXISTS {_function(table)}()")
    for _old, _old_ddl, new, new_ddl in _LIVE_UNIQUE_INDEXES:
        create_index_concurrently(new, new_ddl)
    for old, _old_ddl, _new, _new_ddl in _LIVE_UNIQUE_INDEXES:
        drop_index_concurrently(old)
    for name, _ddl in _LEGACY_INDEXES:
        drop_index_concurrently(name)
    for table, flag, stamp, _stamp_type, _to_aware, _to_legacy in _TABLES:
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS {flag}, DROP COLUMN IF EXISTS {stamp}")


def downgrade() -> None:
    for table, flag, stamp, stamp_type, to_aware, to_legacy in _TABLES:
        op.execute(
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {flag} boolean NOT NULL DEFAULT true, "
            f"ADD COLUMN IF NOT EXISTS {stamp} {stamp_type}"
        )
        op.execute(
            f"UPDATE {table} SET {flag} = false, {stamp} = {to_legacy.format(value='archived_at')} "
            "WHERE archived_at IS NOT NULL"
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
    for name, ddl in _LEGACY_INDEXES:
        create_index_concurrently(name, ddl)
    for old, old_ddl, _new, _new_ddl in _LIVE_UNIQUE_INDEXES:
        create_index_concurrently(old, old_ddl)
    for _old, _old_ddl, new, _new_ddl in _LIVE_UNIQUE_INDEXES:
        drop_index_concurrently(new)
