"""Helpers for extracting Postgres SQLSTATE codes from SQLAlchemy errors.

SQLAlchemy wraps DB-API exceptions twice under ``postgresql+asyncpg``: the
dialect's ``AsyncAdapt_asyncpg_dbapi`` wrapper sits at ``exc.orig`` and the
raw ``asyncpg.exceptions.*`` instance sits at ``exc.orig.__cause__``. Pulling
the stable five-character SQLSTATE off whichever layer exposes it avoids
chasing that wrapper chain with brittle ``isinstance`` checks against the
private asyncpg exception classes — checks that would also miss the wrapper
when SQLAlchemy's dialect changes shape across versions.

Both the dialect wrapper and the raw asyncpg exception expose the same
five-character code (asyncpg uses ``sqlstate``, the dialect wrapper uses
``pgcode``); we read either.

SQLSTATE values are documented at
https://www.postgresql.org/docs/current/errcodes-appendix.html.
"""

from __future__ import annotations

from sqlalchemy.exc import DBAPIError, SQLAlchemyError

PG_UNIQUE_VIOLATION = "23505"
PG_FOREIGN_KEY_VIOLATION = "23503"
PG_UNDEFINED_TABLE = "42P01"
PG_UNDEFINED_COLUMN = "42703"


def sqlstate(exc: SQLAlchemyError) -> str | None:
    """Extract the Postgres SQLSTATE from a SQLAlchemy error; None when it wraps no driver error."""
    orig = getattr(exc, "orig", None)
    for candidate in (orig, getattr(orig, "__cause__", None)):
        if candidate is None:
            continue
        code = getattr(candidate, "pgcode", None) or getattr(candidate, "sqlstate", None)
        if isinstance(code, str) and code:
            return code
    return None


def constraint_name(exc: DBAPIError) -> str | None:
    """Extract the Postgres constraint name from a SQLAlchemy DBAPIError."""
    orig = getattr(exc, "orig", None)
    for candidate in (orig, getattr(orig, "__cause__", None)):
        if candidate is None:
            continue
        name = getattr(candidate, "constraint_name", None)
        if isinstance(name, str) and name:
            return name
        diag = getattr(candidate, "diag", None)
        name = getattr(diag, "constraint_name", None)
        if isinstance(name, str) and name:
            return name
    return None
