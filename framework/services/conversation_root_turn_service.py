"""PostgreSQL root-turn authority. Transactions here must contain database work only."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import timedelta
import uuid

from asyncpg import PostgresError
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError, IntegrityError, TimeoutError as SQLAlchemyTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.connection import get_async_session, get_database, resolved_tenant_name
from framework.database.migration_models import ConversationRootTurnLease

ROOT_TURN_LEASE_SECONDS = 60
ROOT_TURN_RENEWAL_SECONDS = 20
ROOT_TURN_ACQUISITION_TIMEOUT_SECONDS = 960
_LEASE = ConversationRootTurnLease.__table__


class RootTurnAuthorityLost(RuntimeError):
    """The supplied owner no longer has authority for this root turn."""


class RootTurnAuthorityUnavailable(RuntimeError):
    """Database authority could not be established or its transaction terminated."""


@dataclass(frozen=True)
class RootTurnAuthority:
    conversation_id: str
    owner_id: uuid.UUID
    generation: int
    attempt_id: str
    tenant_name: str

    def __post_init__(self) -> None:
        for field in (self.conversation_id, self.attempt_id, self.tenant_name):
            _require_identity(field)
        if not isinstance(self.owner_id, uuid.UUID) or type(self.generation) is not int or self.generation < 1:
            raise ValueError("RootTurnAuthority requires a UUID owner and positive integer generation")


def _require_identity(value: str) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > 255:
        raise ValueError("Root-turn identity must be a nonempty string of at most 255 characters")


def _require_authority(authority: RootTurnAuthority) -> None:
    if not isinstance(authority, RootTurnAuthority):
        raise TypeError("RootTurnAuthority is required")
    if authority.tenant_name != resolved_tenant_name():
        raise ValueError("RootTurnAuthority belongs to a different tenant")


def _matches(authority: RootTurnAuthority):
    return sa.and_(
        _LEASE.c.conversation_id == authority.conversation_id,
        _LEASE.c.owner_id == authority.owner_id,
        _LEASE.c.generation == authority.generation,
        _LEASE.c.attempt_id == authority.attempt_id,
    )


@contextmanager
def _authority_errors() -> Iterator[None]:
    try:
        yield
    except IntegrityError:
        raise
    except (DBAPIError, SQLAlchemyTimeoutError, PostgresError, OSError) as exc:
        raise RootTurnAuthorityUnavailable("Root-turn database authority is unavailable") from exc


async def _bound_transaction(session: AsyncSession) -> None:
    await session.execute(
        sa.text(
            "SELECT set_config('lock_timeout', '5s', true), "
            "set_config('statement_timeout', '10s', true), "
            "set_config('idle_in_transaction_session_timeout', '10s', true)"
        )
    )


async def _lock_root_turn_lease(session: AsyncSession, conversation_id: str) -> None:
    await session.execute(
        sa.select(_LEASE.c.conversation_id).where(_LEASE.c.conversation_id == conversation_id).with_for_update()
    )


async def acquire_root_turn(conversation_id: str, attempt_id: str) -> RootTurnAuthority | None:
    """Acquire once; return None when an unexpired owner already holds the turn."""
    _require_identity(conversation_id)
    _require_identity(attempt_id)
    tenant = resolved_tenant_name()
    if tenant is None:
        raise ValueError("Root-turn acquisition requires a tenant")
    owner_id = uuid.uuid4()
    expires_at = sa.func.clock_timestamp() + timedelta(seconds=ROOT_TURN_LEASE_SECONDS)
    statement = (
        insert(_LEASE)
        .values(
            conversation_id=conversation_id,
            generation=1,
            owner_id=owner_id,
            attempt_id=attempt_id,
            expires_at=expires_at,
        )
        .on_conflict_do_update(
            index_elements=[_LEASE.c.conversation_id],
            set_={
                "generation": _LEASE.c.generation + 1,
                "owner_id": owner_id,
                "attempt_id": attempt_id,
                "expires_at": expires_at,
            },
            where=sa.or_(_LEASE.c.owner_id.is_(None), _LEASE.c.expires_at <= sa.func.clock_timestamp()),
        )
        .returning(_LEASE.c.generation)
    )
    with _authority_errors():
        async with get_async_session() as session, session.begin():
            await _bound_transaction(session)
            generation = await session.scalar(statement)
    if generation is None:
        return None
    return RootTurnAuthority(conversation_id, owner_id, generation, attempt_id, tenant)


async def renew_root_turn(authority: RootTurnAuthority) -> None:
    """An expired owner cannot resurrect itself, even before takeover."""
    _require_authority(authority)
    with _authority_errors():
        async with get_async_session() as session, session.begin():
            await _bound_transaction(session)
            await _lock_root_turn_lease(session, authority.conversation_id)
            renewed = await session.scalar(
                sa.update(_LEASE)
                .where(
                    _matches(authority),
                    _LEASE.c.expires_at > sa.func.clock_timestamp(),
                )
                .values(expires_at=sa.func.clock_timestamp() + timedelta(seconds=ROOT_TURN_LEASE_SECONDS))
                .returning(_LEASE.c.generation)
            )
            if renewed is None:
                raise RootTurnAuthorityLost("Root-turn lease was expired or replaced")


async def release_root_turn(authority: RootTurnAuthority) -> None:
    """Revoke this exact owner's authority while retaining its generation."""
    _require_authority(authority)
    with _authority_errors():
        async with get_async_session() as session, session.begin():
            await _bound_transaction(session)
            released = await session.scalar(
                sa.update(_LEASE)
                .where(_matches(authority))
                .values(
                    owner_id=None,
                    attempt_id=None,
                    expires_at=None,
                )
                .returning(_LEASE.c.generation)
            )
            if released is None:
                raise RootTurnAuthorityLost("Root-turn owner was replaced or released")


@asynccontextmanager
async def guard_root_turn_transaction(session: AsyncSession, authority: RootTurnAuthority) -> AsyncIterator[None]:
    """Own one transaction on the caller's canonical tenant session; retain the fence through commit.

    Enter before touching protected rows. Do not commit, roll back, or await external work inside the guard.
    """
    _require_authority(authority)
    db = await get_database()
    if session.bind is not db.engine:
        raise ValueError("Root-turn guard requires the canonical tenant session")
    if session.in_transaction():
        raise ValueError("Root-turn guard requires a session without an existing transaction")
    with _authority_errors():
        async with session.begin():
            await _bound_transaction(session)
            await _lock_root_turn_lease(session, authority.conversation_id)
            # A separate statement evaluates wall-clock expiry AFTER the lease lock wait.
            valid = await session.scalar(
                sa.select(
                    sa.exists().where(
                        _matches(authority),
                        _LEASE.c.expires_at > sa.func.clock_timestamp(),
                    )
                )
            )
            if not valid:
                raise RootTurnAuthorityLost("Root-turn lease was expired or replaced")
            yield
