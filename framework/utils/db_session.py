"""Session acquisition shared by reads that may join a caller's transaction.

Kept dependency-free so low-level modules (catalog readers, database mixins) can
use it without importing the heavy ``framework.database`` package facade.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any


@asynccontextmanager
async def session_scope(db: Any, session: Any | None) -> AsyncIterator[Any]:
    """Yield a caller-provided session, or open and own one from ``db`` for the call's lifetime.

    Lets a batched read reuse one connection instead of opening a session per query.
    """
    if session is not None:
        yield session
        return
    async with db.async_session_factory() as owned_session:
        yield owned_session
