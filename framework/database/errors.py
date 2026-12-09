"""Typed database lifecycle errors shared by framework and API layers.

``DatabaseError`` and ``ConstraintViolation`` name the SQLAlchemy failures the API layer maps to HTTP responses, so
endpoints catch them without importing SQLAlchemy (LAYER-2). ``framework.database._sqlstate`` classifies them further.
"""

from typing import TypeAlias

from sqlalchemy.exc import (
    IntegrityError,
    InterfaceError,
    OperationalError,
    SQLAlchemyError,
    TimeoutError as PoolTimeoutError,
)

DatabaseError: TypeAlias = SQLAlchemyError
"""Any failure raised by the database layer (connection, timeout, SQL or constraint)."""

ConstraintViolation: TypeAlias = IntegrityError
"""A write rejected by a database constraint (unique, foreign key, not-null or check)."""

DATABASE_UNREACHABLE_ERRORS: tuple[type[SQLAlchemyError], ...] = (OperationalError, InterfaceError, PoolTimeoutError)
"""Failures meaning the database could not be reached or did not answer in time (no SQL or constraint error)."""


class DatabaseBusyError(RuntimeError):
    """Raised when configured database admission capacity is unavailable."""

    def __init__(self, *, scope: str, retry_after_seconds: int):
        self.scope = scope
        self.retry_after_seconds = retry_after_seconds
        super().__init__("Database capacity is temporarily unavailable")


class AgentsNotFoundError(LookupError):
    """Raised when a write names agents that do not exist or are inactive; the write is rolled back."""

    def __init__(self, agent_ids: tuple[str, ...]):
        self.agent_ids = agent_ids
        super().__init__(f"Agents not found: {', '.join(agent_ids)}")


class TenantSchemaNotReady(RuntimeError):
    """The selected tenant is behind the migration required by this application."""
