"""Online index builds for revisions (rulebook MIG-4), lifted from 0450.

Revisions import this module, so it is append-only: a behaviour change ships as ``online_index_v2``.

``CREATE INDEX CONCURRENTLY`` cannot run in a transaction and waits for older transactions, so each build runs in
an autocommit block, skips a valid index, drops an INVALID remnant of an interrupted build, and raises the
session's ``lock_timeout`` to at least 60 seconds for the build only. A five-second DDL lock budget failed a real
online index rollout.
"""

from __future__ import annotations

import re

from alembic import op
import sqlalchemy as sa

_IDENTIFIER = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_MIN_LOCK_TIMEOUT_MS = 60_000


def _checked_name(name: str) -> str:
    if not _IDENTIFIER.fullmatch(name):
        raise ValueError(f"index name {name!r} must be a lowercase SQL identifier")
    return name


def create_index_concurrently(name: str, statement: str) -> None:
    """Build ``name`` with ``statement`` (a ``CREATE [UNIQUE] INDEX CONCURRENTLY <name> ON ...``) unless it is valid."""
    _checked_name(name)
    if not re.match(rf"^\s*CREATE\s+(UNIQUE\s+)?INDEX\s+CONCURRENTLY\s+{name}\s+ON\s", statement, re.IGNORECASE):
        raise ValueError(f"statement for {name} must be CREATE [UNIQUE] INDEX CONCURRENTLY {name} ON ...")
    with op.get_context().autocommit_block():
        connection = op.get_bind()
        valid = connection.execute(
            sa.text("SELECT indisvalid FROM pg_index WHERE indexrelid=to_regclass(:name)"), {"name": name}
        ).scalar_one_or_none()
        if valid is True:
            return
        original_timeout = connection.execute(sa.text("SHOW lock_timeout")).scalar_one()
        lock_ms = int(
            connection.execute(sa.text("SELECT setting FROM pg_settings WHERE name='lock_timeout'")).scalar_one()
        )
        timeout = "0" if lock_ms == 0 else f"{max(lock_ms, _MIN_LOCK_TIMEOUT_MS)}ms"
        connection.execute(sa.text("SELECT set_config('lock_timeout', :timeout, false)"), {"timeout": timeout})
        try:
            if valid is False:
                op.execute(sa.text(f"DROP INDEX CONCURRENTLY {name}"))
            op.execute(sa.text(statement))
        finally:
            connection.execute(
                sa.text("SELECT set_config('lock_timeout', :timeout, false)"), {"timeout": original_timeout}
            )


def drop_index_concurrently(name: str) -> None:
    """Drop ``name`` without blocking writers; a missing index is not an error."""
    _checked_name(name)
    with op.get_context().autocommit_block():
        op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {name}"))
