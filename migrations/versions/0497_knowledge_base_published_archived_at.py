"""Expand: ``knowledge_bases.published_at`` and ``archived_at`` replace the overloaded ``is_active`` (CQ-093 C7x).

A knowledge base's ``is_active`` meant two things: published (a creation or re-index wrote searchable chunks; the
CHECK pairs it with ``source_index_empty``) and, for a system KB whose spec the code no longer ships, retired. One
flag cannot tell "not published yet" from "retired", so a publication finishing on a retired system KB would revive
it. This expand step splits them:

- ``published_at timestamptz``: NULL = not published (queued, building, failed, or an empty index). Only publication,
  index reconciliation and the system-KB catalog sync set or clear it.
- ``archived_at timestamptz``: NULL = not retired. Only system-KB retirement sets it and only the system-KB catalog
  sync (the spec ships again) clears it; publication never touches it.

A KB is usable when ``published_at IS NOT NULL AND archived_at IS NULL``. User deletion is unchanged: a hard delete
plus a purge request, so it needs no archive.

Backfill: a published row (``is_active``) gets ``published_at = now()``; a retired system KB (not active, not an
empty index, ``extra_metadata.managed_by = system_kb``) gets ``archived_at = now()``; every other row keeps both NULL.
A current system KB is never in the retired state: the catalog sync writes ``is_active = NOT source_index_empty``.

``is_active`` now defaults to false: this release's inserts omit it, the previous release's always send it.

A BEFORE INSERT OR UPDATE trigger keeps ``is_active`` derived (``published_at IS NOT NULL AND archived_at IS NULL``)
for the previous release, and maps that release's flag writes onto the new columns while it still runs:

- a writer that sets ``published_at`` or ``archived_at`` (this release) wins; ``is_active`` is derived from them;
- a previous-release write that moves only ``is_active``: true publishes (and, as its catalog sync did, restores a
  returned system KB); false with an empty index unpublishes; false on a system KB retires; any other false
  unpublishes. A previous-release INSERT with ``is_active`` true publishes.

``ck_knowledge_bases_empty_index_unpublished`` (``NOT (source_index_empty AND published_at IS NOT NULL)``) joins the
old CHECK, which the derived flag keeps satisfied until the contract revision drops it. The three ``is_active``
indexes are rebuilt concurrently as partial indexes on usable rows; KB upserts conflict on ``id``, so no
``ON CONFLICT`` uses them as an arbiter and they are dropped. A later contract revision drops ``is_active``, the old
CHECK and the trigger.

Revision ID: 0497_knowledge_base_published_archived_at
Revises: 0496_artifact_archived_at
Create Date: 2026-12-09
"""

from __future__ import annotations

from alembic import op

from migrations.online_index_v1 import create_index_concurrently, drop_index_concurrently

revision = "0497_knowledge_base_published_archived_at"
down_revision = "0496_artifact_archived_at"
branch_labels = None
depends_on = None
backward_compatible = True

_FUNCTION = "knowledge_bases_sync_published_archived_at"
_SYSTEM_KB = """extra_metadata @> '{"managed_by": "system_kb"}'::jsonb"""
_USABLE = "published_at IS NOT NULL AND archived_at IS NULL"
_CHECK = "ck_knowledge_bases_empty_index_unpublished"
# Built by the upgrade, dropped by the downgrade: (name, CREATE statement).
_USABLE_INDEXES = (
    (
        "idx_knowledge_bases_usable_available",
        f"CREATE INDEX CONCURRENTLY idx_knowledge_bases_usable_available ON knowledge_bases (available) "
        f"WHERE {_USABLE}",
    ),
    (
        "idx_knowledge_bases_usable_owner_scope",
        "CREATE INDEX CONCURRENTLY idx_knowledge_bases_usable_owner_scope "
        f"ON knowledge_bases (owner_provider, owner_scope_type, owner_scope_id) WHERE {_USABLE}",
    ),
)
# Dropped by the upgrade, restored by the downgrade: (name, CREATE statement).
_LEGACY_INDEXES = (
    (
        "idx_knowledge_bases_is_active",
        "CREATE INDEX CONCURRENTLY idx_knowledge_bases_is_active ON knowledge_bases (is_active)",
    ),
    (
        "idx_knowledge_bases_available_active",
        "CREATE INDEX CONCURRENTLY idx_knowledge_bases_available_active ON knowledge_bases (available, is_active)",
    ),
    (
        "idx_knowledge_bases_owner_scope",
        "CREATE INDEX CONCURRENTLY idx_knowledge_bases_owner_scope "
        "ON knowledge_bases (owner_provider, owner_scope_type, owner_scope_id, is_active)",
    ),
)


def upgrade() -> None:
    op.execute("ALTER TABLE knowledge_bases ADD COLUMN IF NOT EXISTS published_at timestamptz")
    op.execute("ALTER TABLE knowledge_bases ADD COLUMN IF NOT EXISTS archived_at timestamptz")
    # This release's inserts omit the derived flag; the previous release's always send it explicitly.
    op.execute("ALTER TABLE knowledge_bases ALTER COLUMN is_active SET DEFAULT false")
    op.execute("UPDATE knowledge_bases SET published_at = now() WHERE published_at IS NULL AND is_active")
    op.execute(
        "UPDATE knowledge_bases SET archived_at = now() "
        f"WHERE archived_at IS NULL AND NOT is_active AND NOT source_index_empty AND {_SYSTEM_KB}"
    )
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION {_FUNCTION}() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.published_at IS NULL AND NEW.archived_at IS NULL AND NEW.is_active THEN
                    NEW.published_at := now();
                END IF;
            ELSIF NEW.published_at IS NOT DISTINCT FROM OLD.published_at
                  AND NEW.archived_at IS NOT DISTINCT FROM OLD.archived_at
                  AND NEW.is_active IS DISTINCT FROM OLD.is_active THEN
                IF NEW.is_active THEN
                    NEW.published_at := COALESCE(NEW.published_at, now());
                    NEW.archived_at := NULL;
                ELSIF NEW.source_index_empty THEN
                    NEW.published_at := NULL;
                ELSIF NEW.{_SYSTEM_KB} THEN
                    NEW.archived_at := now();
                ELSE
                    NEW.published_at := NULL;
                END IF;
            END IF;
            NEW.is_active := NEW.published_at IS NOT NULL AND NEW.archived_at IS NULL;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(f"DROP TRIGGER IF EXISTS {_FUNCTION} ON knowledge_bases")
    op.execute(
        f"CREATE TRIGGER {_FUNCTION} BEFORE INSERT OR UPDATE ON knowledge_bases "
        f"FOR EACH ROW EXECUTE FUNCTION {_FUNCTION}()"
    )
    op.execute(f"ALTER TABLE knowledge_bases DROP CONSTRAINT IF EXISTS {_CHECK}")
    op.execute(
        f"ALTER TABLE knowledge_bases ADD CONSTRAINT {_CHECK} "
        "CHECK (NOT (source_index_empty AND published_at IS NOT NULL)) NOT VALID"
    )
    op.execute(f"ALTER TABLE knowledge_bases VALIDATE CONSTRAINT {_CHECK}")
    for name, ddl in _USABLE_INDEXES:
        create_index_concurrently(name, ddl)
    for name, _ddl in _LEGACY_INDEXES:
        drop_index_concurrently(name)


def downgrade() -> None:
    op.execute(f"DROP TRIGGER IF EXISTS {_FUNCTION} ON knowledge_bases")
    op.execute(f"DROP FUNCTION IF EXISTS {_FUNCTION}()")
    op.execute(f"UPDATE knowledge_bases SET is_active = ({_USABLE})")
    op.execute("ALTER TABLE knowledge_bases ALTER COLUMN is_active SET DEFAULT true")
    op.execute(f"ALTER TABLE knowledge_bases DROP CONSTRAINT IF EXISTS {_CHECK}")
    for name, ddl in _LEGACY_INDEXES:
        create_index_concurrently(name, ddl)
    for name, _ddl in _USABLE_INDEXES:
        drop_index_concurrently(name)
    op.execute("ALTER TABLE knowledge_bases DROP COLUMN IF EXISTS archived_at")
    op.execute("ALTER TABLE knowledge_bases DROP COLUMN IF EXISTS published_at")
