"""The connection envelope every Alembic lineage runs under, core or extension (rulebook MIG-4, CQ-092).

Both environments (``migrations/env.py`` for core, ``framework/extensions/alembic/env.py`` for each extension lineage)
build their engine and their migration context through this module, so the operator's
``AGENTFLOW_MIGRATION_LOCK_TIMEOUT_SECONDS`` and ``AGENTFLOW_MIGRATION_STATEMENT_TIMEOUT_SECONDS`` and one transaction
per migration apply to every lineage. The rule ``MIG-4/migration-envelope`` keeps both environments on it.
"""

from __future__ import annotations

from collections.abc import Sequence
import re
from typing import TypedDict

from sqlalchemy import create_engine, pool
from sqlalchemy.engine import Engine, make_url

# A libpq ``options`` value is split on whitespace; a search_path entry must stay one plain identifier.
_PLAIN_IDENTIFIER = re.compile(r"^[a-z_][a-z0-9_]*$")


class MigrationContextOptions(TypedDict):
    transaction_per_migration: bool


def migration_timeouts() -> tuple[int, int]:
    """The operator's (lock_timeout, statement_timeout) in seconds for migrations."""
    from agentflow_core.config.settings import (
        settings,  # noqa: PLC0415  # LAYER-1: migrations read settings only when they run
    )

    return settings.AGENTFLOW_MIGRATION_LOCK_TIMEOUT_SECONDS, settings.AGENTFLOW_MIGRATION_STATEMENT_TIMEOUT_SECONDS


def migration_context_options() -> MigrationContextOptions:
    """Options every lineage passes to ``context.configure``: each revision commits on its own.

    A failed revision then rolls back alone, the version table names the last revision that committed, and no lock
    is held from the first revision to the last.
    """
    return {"transaction_per_migration": True}


def migration_connection_options(database_url: str, *, search_path: Sequence[str] = ()) -> str:
    """The libpq startup ``options`` for a migration connection: UTC, the operator timeouts, an optional search_path.

    Startup options, unlike ``SET`` statements, bind the whole session without SQLAlchemy autobegin opening an
    external transaction around the batch, which would defeat one transaction per migration.
    """
    existing_options = make_url(database_url).query.get("options", "")
    if not isinstance(existing_options, str):
        raise RuntimeError("Migration connection options must be one exact string")
    for entry in search_path:
        if not _PLAIN_IDENTIFIER.fullmatch(entry):
            raise ValueError(f"Migration search_path entries must be plain lowercase identifiers; got {entry!r}")
    lock_seconds, statement_seconds = migration_timeouts()
    parts = [existing_options, "-c timezone=UTC", f"-c lock_timeout={lock_seconds}s"]
    parts.append(f"-c statement_timeout={statement_seconds}s")
    if search_path:
        parts.append(f"-c search_path={','.join(search_path)}")
    return " ".join(part for part in parts if part).strip()


def create_migration_engine(database_url: str, *, search_path: Sequence[str] = ()) -> Engine:
    """A NullPool engine whose every connection carries the migration envelope."""
    options = migration_connection_options(database_url, search_path=search_path)
    return create_engine(database_url, poolclass=pool.NullPool, hide_parameters=True, connect_args={"options": options})


def offline_session_statements() -> tuple[str, ...]:
    """The same envelope as SQL, for offline (``--sql``) script generation."""
    lock_seconds, statement_seconds = migration_timeouts()
    return (
        "SET TIME ZONE 'UTC'",
        f"SET lock_timeout = '{lock_seconds}s'",
        f"SET statement_timeout = '{statement_seconds}s'",
    )


__all__ = [
    "MigrationContextOptions",
    "create_migration_engine",
    "migration_connection_options",
    "migration_context_options",
    "migration_timeouts",
    "offline_session_statements",
]
