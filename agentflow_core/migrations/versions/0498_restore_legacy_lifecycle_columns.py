"""Restore the legacy lifecycle pairs that 0480 dropped before a stable release stopped mapping them (ES-1059).

0468 made ``archived_at`` (NULL = live) the one lifecycle column of ``llm_configurations``,
``custom_api_integrations`` and ``slack_installations`` and kept the legacy pair (``is_active`` + ``deleted_at``, or
``is_enabled`` + ``disabled_at``) derived from it by a ``{table}_sync_archived_at`` trigger. 0480 then dropped the six
columns in the same release that stopped mapping them. The current stable release (v0.8.0, head 0454) still maps
them and selects them on every read, so it fails against any schema 0480 has run on. This revision puts them back,
so the previous release keeps working during a rolling deploy:

- the six columns are re-added (``ADD COLUMN IF NOT EXISTS``) and backfilled from ``archived_at``;
- the three 0468 sync triggers are recreated, so a previous-release write to the pair still moves ``archived_at``;
- the four plain legacy indexes are recreated (concurrently).

Two deliberate differences from the schema v0.8.0 last saw:

- ``llm_configurations.deleted_at`` comes back as ``timestamptz``, not the naive ``timestamp`` it was (DATA-2). The
  trigger copies it to and from ``archived_at`` unconverted, like the other two tables.
- The partial unique indexes stay on ``archived_at IS NULL`` (0480's ``uq_llm_configs_live_provider`` and
  ``uq_custom_api_integrations_live_slug``). They cover the same live rows as the legacy-pair indexes they replaced,
  and no v0.8.0 upsert names those as a conflict target.

The application still does not map the restored columns. A later contract revision drops them again once a stable
release that includes this one is serving everywhere (ES-1022). The downgrade drops them as 0480 did.

Revision ID: 0498_restore_legacy_lifecycle_columns
Revises: 0497_knowledge_base_published_archived_at
Create Date: 2026-12-09
"""

from __future__ import annotations

from alembic import op

from migrations.online_index_v1 import create_index_concurrently, drop_index_concurrently

revision = "0498_restore_legacy_lifecycle_columns"
down_revision = "0497_knowledge_base_published_archived_at"
branch_labels = None
depends_on = None
backward_compatible = True

# (table, legacy flag, legacy timestamp). Every legacy timestamp is timestamptz, so it mirrors archived_at as is.
_TABLES = (
    ("llm_configurations", "is_active", "deleted_at"),
    ("custom_api_integrations", "is_active", "deleted_at"),
    ("slack_installations", "is_enabled", "disabled_at"),
)
# Plain indexes on a legacy column, as 0480 dropped them: (name, CREATE statement).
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


def _function(table: str) -> str:
    return f"{table}_sync_archived_at"


def upgrade() -> None:
    for table, flag, stamp in _TABLES:
        op.execute(
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {flag} boolean NOT NULL DEFAULT true, "
            f"ADD COLUMN IF NOT EXISTS {stamp} timestamptz"
        )
        op.execute(
            f"UPDATE {table} SET {flag} = (archived_at IS NULL), {stamp} = archived_at "
            f"WHERE {flag} IS DISTINCT FROM (archived_at IS NULL) OR {stamp} IS DISTINCT FROM archived_at"
        )
        # The 0468 trigger body, with the identity conversion every timestamptz legacy column uses.
        op.execute(
            f"""
            CREATE OR REPLACE FUNCTION {_function(table)}() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP = 'INSERT' THEN
                    IF NEW.archived_at IS NULL AND NEW.{stamp} IS NOT NULL THEN
                        NEW.archived_at := NEW.{stamp};
                    END IF;
                ELSIF NEW.archived_at IS NOT DISTINCT FROM OLD.archived_at THEN
                    IF NEW.{stamp} IS DISTINCT FROM OLD.{stamp} THEN
                        NEW.archived_at := NEW.{stamp};
                    ELSIF NEW.{flag} IS DISTINCT FROM OLD.{flag} THEN
                        NEW.archived_at := CASE WHEN NEW.{flag} THEN NULL ELSE now() END;
                    END IF;
                END IF;
                NEW.{stamp} := NEW.archived_at;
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


def downgrade() -> None:
    for table, _flag, _stamp in _TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS {_function(table)} ON {table}")
        op.execute(f"DROP FUNCTION IF EXISTS {_function(table)}()")
    for name, _ddl in _LEGACY_INDEXES:
        drop_index_concurrently(name)
    for table, flag, stamp in _TABLES:
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS {flag}, DROP COLUMN IF EXISTS {stamp}")
