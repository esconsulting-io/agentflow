"""Session acquisition for data-access code that may join a caller's transaction (rulebook QRY-1).

A data-access function takes ``session: AsyncSession | None`` and opens it through one of these scopes, so a caller
that already holds a session passes it down instead of paying another pool checkout and admission permit:

- :func:`session_scope` for reads: join the caller's session, or open one for the call.
- :func:`write_scope` for writes: join the caller's open transaction (the caller commits), or open a session and own
  one transaction that commits when the block exits cleanly and rolls back when it raises.
- :func:`per_item_transactions` for a worker loop: one session and transaction per item, so a failing item rolls
  back alone.

``framework.database.connection.tenant_session_scope`` and ``tenant_write_scope`` do the same against the current
tenant's database, for code that reaches it through ``get_async_session`` rather than a database object.

Kept dependency-free so low-level modules (catalog readers, database mixins) can use it without importing the heavy
``framework.database`` package facade.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, TypeVar

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

_Item = TypeVar("_Item")
_Result = TypeVar("_Result")


@asynccontextmanager
async def session_scope(db: Any, session: AsyncSession | None) -> AsyncIterator[AsyncSession]:
    """Yield a caller-provided session, or open and own one from ``db`` for the call's lifetime.

    Lets a batched read reuse one connection instead of opening a session per query.
    """
    if session is not None:
        yield session
        return
    async with db.async_session_factory() as owned_session:
        yield owned_session


@asynccontextmanager
async def write_scope(db: Any, session: AsyncSession | None) -> AsyncIterator[AsyncSession]:
    """Join the caller's open transaction, or open a session from ``db`` and own one transaction for the block.

    A joined session is the caller's to commit or roll back, so the block never does either. An owned transaction
    commits when the block exits cleanly and rolls back when it raises.
    """
    if session is not None:
        require_open_transaction(session)
        yield session
        return
    async with db.async_session_factory() as owned_session, owned_session.begin():
        yield owned_session


def require_open_transaction(session: AsyncSession) -> None:
    """Refuse to join a session whose caller holds no open transaction to commit."""
    if not session.in_transaction():
        raise RuntimeError(
            "write_scope joined a session with no open transaction. The caller owns the commit, so it must hold an"
            " open transaction (session.begin(), or any statement already run) before passing the session down."
        )


async def per_item_transactions(
    db: Any,
    items: Iterable[_Item],
    work: Callable[[_Item, AsyncSession], Awaitable[_Result]],
) -> AsyncIterator[_Result]:
    """Run ``work(item, session)`` for each item in its own session from ``db``, yielding each result in order.

    Every item is its own unit of work: a failing item never rolls back one that already committed.

    - ``work`` may commit at its own points, for a unit that commits more than once (a lease committed before remote
      I/O, then the settlement). Whatever it leaves open when it returns commits before the result is yielded.
    - When ``work`` raises, that item's open transaction rolls back as its session closes, earlier items stay
      committed, and the exception propagates: the loop stops, and later items never start.
    - Each session closes before its result is yielded, so the consumer holds no connection between items and may
      stop iterating at any point.
    """
    for item in items:
        async with db.async_session_factory() as session:
            result = await work(item, session)
            if session.in_transaction():
                await session.commit()
        yield result
