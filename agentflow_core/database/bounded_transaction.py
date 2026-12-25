"""Named timeout profiles for transactions that lock or scan (rulebook QRY-3).

Every Postgres timeout a transaction sets is spelled here, once, as a profile. Call sites name the profile they need;
the ``QRY-3/db-timeout-literal`` rule (``rules/qry_3_db_timeout_literal.py``) keeps timeout literals out of every
other module.

Profiles are transaction-local (``set_config(..., true)``, the same as ``SET LOCAL``), so they end with the
transaction and never leak into a pooled connection's next user.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

if TYPE_CHECKING:
    import asyncpg


@dataclass(frozen=True, slots=True)
class Bounds:
    """Transaction-local limits. ``None`` leaves that setting at the session default."""

    statement: str | None = None
    lock: str | None = None
    idle_in_transaction: str | None = None


class TimeoutProfile(Enum):
    """Why a transaction is bounded, and how tightly. Add a profile here rather than spelling a timeout inline."""

    # Short row-lock claims on queues and leases: fail fast and let the caller retry.
    QUEUE_CLAIM = Bounds(lock="2s")
    # Background recovery and repair writers: never wait out a stuck holder.
    RECOVERY = Bounds(statement="10s", lock="2s")
    # Writes owned end to end by one module that must not hold a row lock past a stalled client.
    OWNED_WRITE = Bounds(statement="10s", lock="5s", idle_in_transaction="10s")
    # Page-sized maintenance writes (backfills, receipts).
    MAINTENANCE_PAGE = Bounds(statement="10s", lock="5s")
    # Interactive diagnostics and status reads.
    DIAGNOSTIC_READ = Bounds(statement="5s")
    # Lookups on a request path that must answer quickly or not at all.
    FAST_READ = Bounds(statement="2s")
    # Background reporting that may scan one large closed period.
    REPORTING_SCAN = Bounds(statement="120s", lock="2s")
    # Read-only operator audits on a dedicated connection.
    OPERATOR_AUDIT = Bounds(statement="30s", lock="1s", idle_in_transaction="30s")
    # One KB vector/keyword search statement: ends just inside the retrieval tool's 32s budget, so a slow HNSW walk
    # is cancelled in Postgres instead of running on after the tool has given up.
    VECTOR_SEARCH = Bounds(statement="30s")
    # The root-turn lease fence: one FOR SHARE read that must not queue behind a takeover for long.
    ROOT_TURN_FENCE = Bounds(lock="5s")
    # A request snapshot capture committed before its provider call: a wait past this fails the capture, never the call.
    REQUEST_CAPTURE = Bounds(statement="5s", lock="1s", idle_in_transaction="10s")

    @property
    def bounds(self) -> Bounds:
        return self.value


# A setting the profile leaves unset is re-applied with its current value, so one fixed statement serves every
# profile and no SQL is built at runtime.
_APPLY = sa.text(
    "SELECT set_config('statement_timeout', coalesce(:statement, current_setting('statement_timeout')), true), "
    "set_config('lock_timeout', coalesce(:lock, current_setting('lock_timeout')), true), "
    "set_config('idle_in_transaction_session_timeout', "
    "coalesce(:idle_in_transaction, current_setting('idle_in_transaction_session_timeout')), true)"
)


# The same statement for a raw asyncpg connection, which takes positional binds.
_APPLY_ASYNCPG = (
    "SELECT set_config('statement_timeout', coalesce($1::text, current_setting('statement_timeout')), true), "
    "set_config('lock_timeout', coalesce($2::text, current_setting('lock_timeout')), true), "
    "set_config('idle_in_transaction_session_timeout', "
    "coalesce($3::text, current_setting('idle_in_transaction_session_timeout')), true)"
)


def profile_statement(profile: TimeoutProfile) -> sa.TextClause:
    """The ``SELECT set_config(...)`` statement that applies ``profile`` to the current transaction."""
    bounds = profile.bounds
    return _APPLY.bindparams(
        statement=bounds.statement, lock=bounds.lock, idle_in_transaction=bounds.idle_in_transaction
    )


async def apply_profile(target: AsyncSession | AsyncConnection, profile: TimeoutProfile) -> None:
    """Bound the transaction ``target`` is in (or starts) by ``profile``."""
    await target.execute(profile_statement(profile))


async def apply_profile_asyncpg(connection: asyncpg.Connection, profile: TimeoutProfile) -> None:
    """Bound the open transaction on a raw asyncpg ``connection`` by ``profile``.

    The connection must already be inside ``conn.transaction()``: outside one the settings would last only for this
    statement.
    """
    if not connection.is_in_transaction():
        raise RuntimeError("apply_profile_asyncpg needs an open transaction on the asyncpg connection")
    bounds = profile.bounds
    await connection.execute(_APPLY_ASYNCPG, bounds.statement, bounds.lock, bounds.idle_in_transaction)


_LOCK_SETTING = "lock_timeout"
_LOCK_WAIT = sa.text(
    "SELECT current_setting('lock_timeout') AS previous, set_config('lock_timeout', :lock, true) AS applied"
)
_RESTORE_LOCK_WAIT = sa.text("SELECT set_config('lock_timeout', :previous, true)")


@dataclass(frozen=True, slots=True)
class StatementLockWait:
    """Pieces that bound lock waits for exactly one statement and restore the caller's bound in that statement.

    Select from ``source``, gate the locking read on ``applied`` (a LATERAL join, so it runs after the bound is set),
    select ``restore`` so the caller's ``lock_timeout`` comes back, and pass ``params`` with the statement's own
    parameters. One round trip, no window where the bound outlives the statement.
    """

    source: sa.Subquery
    applied: sa.ColumnElement[Any]
    restore: sa.ColumnElement[Any]
    params: dict[str, str]


def statement_lock_wait(profile: TimeoutProfile, *, alias: str = "bounded") -> StatementLockWait:
    """Pieces that apply ``profile``'s lock bound to one statement (see ``StatementLockWait``)."""
    lock = profile.bounds.lock
    if lock is None:
        raise ValueError(f"{profile.name} sets no lock bound")
    bind = f"{alias}_lock_wait"
    source = sa.select(
        sa.func.current_setting(_LOCK_SETTING).label("previous"),
        sa.func.set_config(_LOCK_SETTING, sa.bindparam(bind, type_=sa.Text), sa.true()).label("applied"),
    ).subquery(alias)
    return StatementLockWait(
        source=source,
        applied=source.c.applied,
        restore=sa.func.set_config(_LOCK_SETTING, source.c.previous, sa.true()),
        params={bind: lock},
    )


@asynccontextmanager
async def lock_wait(session: AsyncSession, seconds: float) -> AsyncIterator[None]:
    """Bound lock waits inside the block to ``seconds``, then restore the transaction's previous ``lock_timeout``.

    For one contended lock inside a longer transaction (an advisory lock, a row claim). A wait that times out raises
    ``55P03`` and aborts the transaction, so nothing is restored on error: rolling back discards the setting anyway.
    """
    previous = (await session.execute(_LOCK_WAIT, {"lock": f"{max(1, round(seconds * 1000))}ms"})).scalar_one()
    yield
    await session.execute(_RESTORE_LOCK_WAIT, {"previous": previous})
