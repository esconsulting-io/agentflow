"""Database handle types for code above the stores (LAYER-2).

API endpoints pass a caller's session or a store's result rows through without querying them, so they name these
types instead of importing SQLAlchemy. Queries, transactions and ORM models stay in ``framework.database`` stores and
``framework.services``.
"""

from typing import TypeAlias

from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

DbSession: TypeAlias = AsyncSession
"""An open database session, passed through to stores so several reads or writes share one transaction."""

DbRow: TypeAlias = RowMapping
"""One result row from a store read, keyed by column name."""
