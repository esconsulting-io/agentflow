"""Migration-time guard: an extension lineage must leave core's ``public`` schema DDL unchanged (MIG-4, CQ-092).

The extension Alembic environment snapshots the ``public`` schema from ``pg_catalog`` (relations, columns, indexes and
constraints) before the lineage runs, and compares it again inside each revision's own transaction, after the revision
ran and before it commits. Any difference raises ``PublicSchemaChangedError``, which rolls that revision back, so an
extension cannot add, drop or alter core-owned objects. Writing rows into public tables (a documented data transform)
and foreign keys from extension tables to public tables are not DDL on ``public`` and stay allowed.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.engine import Connection

# One row per public-schema object, as (kind, identity, definition). Names come from pg_class/pg_constraint directly,
# never through ::regclass, so the snapshot does not depend on the session search_path.
_PUBLIC_SCHEMA_SNAPSHOT = text(
    """
    SELECT 'relation' AS kind, c.relname AS identity, c.relkind::text AS definition
    FROM pg_catalog.pg_class c
    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public'
    UNION ALL
    SELECT 'column', c.relname || '.' || a.attname,
           pg_catalog.format_type(a.atttypid, a.atttypmod)
           || CASE WHEN a.attnotnull THEN ' NOT NULL' ELSE '' END
           || COALESCE(' DEFAULT ' || pg_catalog.pg_get_expr(d.adbin, d.adrelid), '')
    FROM pg_catalog.pg_attribute a
    JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    LEFT JOIN pg_catalog.pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
    WHERE n.nspname = 'public' AND a.attnum > 0 AND NOT a.attisdropped
    UNION ALL
    SELECT 'index', ic.relname, pg_catalog.pg_get_indexdef(i.indexrelid)
    FROM pg_catalog.pg_index i
    JOIN pg_catalog.pg_class ic ON ic.oid = i.indexrelid
    JOIN pg_catalog.pg_namespace n ON n.oid = ic.relnamespace
    WHERE n.nspname = 'public'
    UNION ALL
    SELECT 'constraint', c.relname || '.' || con.conname, pg_catalog.pg_get_constraintdef(con.oid)
    FROM pg_catalog.pg_constraint con
    JOIN pg_catalog.pg_namespace n ON n.oid = con.connamespace
    LEFT JOIN pg_catalog.pg_class c ON c.oid = con.conrelid
    WHERE n.nspname = 'public'
    """
)

PublicSchemaSnapshot = frozenset[tuple[str, str, str]]


class PublicSchemaChangedError(RuntimeError):
    """An extension migration changed core-owned ``public`` schema DDL."""


@dataclass(frozen=True, slots=True)
class PublicSchemaDiff:
    added: tuple[tuple[str, str, str], ...]
    removed: tuple[tuple[str, str, str], ...]

    def __bool__(self) -> bool:
        return bool(self.added or self.removed)

    def describe(self, *, limit: int = 10) -> str:
        lines = [f"+ {kind} {identity}: {definition}" for kind, identity, definition in self.added[:limit]]
        lines += [f"- {kind} {identity}: {definition}" for kind, identity, definition in self.removed[:limit]]
        hidden = len(self.added) + len(self.removed) - len(lines)
        if hidden > 0:
            lines.append(f"... and {hidden} more")
        return "\n".join(lines)


def snapshot_public_schema(connection: Connection) -> PublicSchemaSnapshot:
    """Every public-schema relation, column, index and constraint with its definition."""
    rows = connection.execute(_PUBLIC_SCHEMA_SNAPSHOT).all()
    return frozenset((str(kind), str(identity), str(definition)) for kind, identity, definition in rows)


def diff_public_schema(before: PublicSchemaSnapshot, after: PublicSchemaSnapshot) -> PublicSchemaDiff:
    return PublicSchemaDiff(added=tuple(sorted(after - before)), removed=tuple(sorted(before - after)))


def assert_public_schema_unchanged(
    connection: Connection, before: PublicSchemaSnapshot, *, extension_id: str, revision: str
) -> None:
    """Raise ``PublicSchemaChangedError`` when ``public`` DDL differs from ``before``."""
    diff = diff_public_schema(before, snapshot_public_schema(connection))
    if diff:
        raise PublicSchemaChangedError(
            f"Extension {extension_id!r} revision {revision!r} changed core-owned public schema DDL; extension "
            f"migrations may only change their own schema (docs/extending.md, 'Extension database migrations'):\n"
            f"{diff.describe()}"
        )


__all__ = [
    "PublicSchemaChangedError",
    "PublicSchemaDiff",
    "PublicSchemaSnapshot",
    "assert_public_schema_unchanged",
    "diff_public_schema",
    "snapshot_public_schema",
]
