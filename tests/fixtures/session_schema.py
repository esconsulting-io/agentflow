"""Fail the test that commits a schema change to the worker's shared session database.

Every later test on the worker would run against that schema, and fail or pass because of the order the tests ran in.
A test that replays a migration rolls it back, and a test that has to commit one runs on its own clone
(``clone_migrated_tenant``).

After each test, one query reads which transactions wrote PostgreSQL's catalogs. Only when that changed are the schemas
compared. Databases that a test clones for itself are not checked. Neither are rows: a test that leaves rows behind in
the shared database passes.
"""

import os

import psycopg
import pytest
from sqlalchemy.engine import make_url

from tests.fixtures import session_database

# Committed DDL writes or removes a row in at least one of these, or changes what _WRITERS reads from the last two.
_CATALOGS = (
    "pg_attrdef",
    "pg_attribute",
    "pg_constraint",
    "pg_enum",
    "pg_extension",
    "pg_index",
    "pg_proc",
    "pg_rewrite",
    "pg_trigger",
    "pg_type",
)
# Two kinds of write are not schema changes: TRUNCATE gives a table's pg_class row new storage, and PostgreSQL adds
# schemas to pg_namespace for a connection that makes a temporary table.
_WRITERS = (
    "SELECT "
    + "".join(f"(SELECT (count(*), sum(xmin::text::bigint))::text FROM {catalog}), " for catalog in _CATALOGS)
    + """
    (SELECT sum(hashtext(concat_ws(' ', relname, relkind, relpersistence, relrowsecurity, reloptions, relpartbound)))
     FROM pg_class WHERE relnamespace = 'public'::regnamespace),
    (SELECT (count(*), sum(xmin::text::bigint))::text FROM pg_namespace WHERE nspname !~ '^pg_(toast_)?temp_')
"""
)
# One line per object, so a difference names it.
_SCHEMA = """
WITH tables AS (
    SELECT * FROM pg_class WHERE relnamespace = 'public'::regnamespace
)
SELECT format('column %s.%s %s position=%s not_null=%s identity=%s generated=%s collation=%s default=%s',
              t.relname, a.attname, format_type(a.atttypid, a.atttypmod), a.attnum, a.attnotnull, a.attidentity,
              a.attgenerated, a.attcollation, pg_get_expr(d.adbin, d.adrelid))
FROM tables t
JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum > 0 AND NOT a.attisdropped
LEFT JOIN pg_attrdef d ON d.adrelid = t.oid AND d.adnum = a.attnum
WHERE t.relkind IN ('r', 'p', 'v', 'm')
UNION ALL
SELECT format('relation %s kind=%s persistence=%s row_security=%s options=%s partition=%s view=%s',
              relname, relkind, relpersistence, relrowsecurity, reloptions, pg_get_expr(relpartbound, oid),
              CASE WHEN relkind IN ('v', 'm') THEN pg_get_viewdef(oid) END)
FROM tables
UNION ALL
SELECT format('constraint %s on %s valid=%s %s', conname, conrelid::regclass, convalidated, pg_get_constraintdef(oid))
FROM pg_constraint WHERE connamespace = 'public'::regnamespace
UNION ALL
SELECT format('index valid=%s %s', i.indisvalid, pg_get_indexdef(i.indexrelid))
FROM pg_index i JOIN tables t ON t.oid = i.indexrelid
UNION ALL
SELECT format('trigger enabled=%s %s', g.tgenabled, pg_get_triggerdef(g.oid))
FROM pg_trigger g JOIN tables t ON t.oid = g.tgrelid WHERE NOT g.tgisinternal
UNION ALL
SELECT format('function %s body=%s', p.oid::regprocedure, md5(p.prosrc))
FROM pg_proc p
WHERE p.pronamespace = 'public'::regnamespace
  AND NOT EXISTS (SELECT FROM pg_depend WHERE objid = p.oid AND deptype = 'e')
UNION ALL
SELECT format('enum %s %s', t.typname, array_agg(e.enumlabel ORDER BY e.enumsortorder))
FROM pg_type t JOIN pg_enum e ON e.enumtypid = t.oid GROUP BY t.oid, t.typname
UNION ALL
SELECT format('schema %s', nspname) FROM pg_namespace WHERE nspname !~ '^pg_(toast_)?temp_'
UNION ALL
SELECT format('extension %s %s', extname, extversion) FROM pg_extension
"""


class SessionSchema:
    """The schema that a database had after the last test, read over one connection that stays open between tests."""

    def __init__(self, url: str) -> None:
        self._connection = psycopg.connect(url, autocommit=True, options="-c lock_timeout=10s")
        self._writers = self._connection.execute(_WRITERS).fetchone()
        self._objects = self._read_objects()

    def close(self) -> None:
        self._connection.close()

    def _read_objects(self) -> set[str]:
        return {line for (line,) in self._connection.execute(_SCHEMA)}

    def changes(self) -> list[str]:
        """What was added (``+``) and removed (``-``) since the last call."""
        writers = self._connection.execute(_WRITERS).fetchone()
        if writers == self._writers:
            return []
        objects = self._read_objects()
        before, self._writers, self._objects = self._objects, writers, objects
        return [f"- {line}" for line in sorted(before - objects)] + [f"+ {line}" for line in sorted(objects - before)]


_session_schema: SessionSchema | None = None


def start_session_schema_check(config: pytest.Config) -> None:
    """Read the schema before the first test, if this process has a session database."""
    global _session_schema
    if session_database.SESSION_TENANT in session_database._provisioned_databases:
        url = make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql")
        _session_schema = SessionSchema(url.render_as_string(hide_password=False))
        config.add_cleanup(_session_schema.close)


def describe_schema_change(nodeid: str) -> str | None:
    changes = _session_schema.changes() if _session_schema is not None else []
    if not changes:
        return None
    return (
        f"{nodeid} committed a schema change to the session database, which every later test on this worker shares. "
        "Roll it back, or run the test on its own clone (clone_migrated_tenant):\n" + "\n".join(changes)
    )
