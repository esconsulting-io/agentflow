"""QRY-3: named timeout profiles apply transaction-locally on a real Postgres session."""

from __future__ import annotations

import pytest
from sqlalchemy import func, select, text, true

from framework.database.bounded_transaction import TimeoutProfile, apply_profile, lock_wait, statement_lock_wait
from framework.database.connection import get_async_session

pytestmark = pytest.mark.integration

_SETTINGS = text(
    "SELECT current_setting('statement_timeout'), current_setting('lock_timeout'), "
    "current_setting('idle_in_transaction_session_timeout')"
)


async def test_profiles_bound_only_their_own_transaction(requires_database: str) -> None:  # noqa: ARG001
    async with get_async_session() as session:
        before = tuple((await session.execute(_SETTINGS)).one())
        await session.commit()

        async with session.begin():
            await apply_profile(session, TimeoutProfile.OWNED_WRITE)
            inside = tuple((await session.execute(_SETTINGS)).one())
        assert inside == ("10s", "5s", "10s")

        # A profile that leaves a setting unset keeps that setting's session value.
        async with session.begin():
            await apply_profile(session, TimeoutProfile.QUEUE_CLAIM)
            claim = tuple((await session.execute(_SETTINGS)).one())
        assert claim == (before[0], "2s", before[2])

        assert tuple((await session.execute(_SETTINGS)).one()) == before


def test_every_profile_has_distinct_bounds() -> None:
    # Enum members with equal values alias each other, which would silently merge two profiles.
    assert len({profile.value for profile in TimeoutProfile}) == len(TimeoutProfile.__members__)


async def test_lock_wait_bounds_then_restores_the_previous_lock_timeout(requires_database: str) -> None:  # noqa: ARG001
    async with get_async_session() as session, session.begin():
        await session.execute(text("SELECT set_config('lock_timeout', '7s', true)"))
        async with lock_wait(session, 1.5):
            assert (await session.execute(text("SHOW lock_timeout"))).scalar_one() == "1500ms"
        assert (await session.execute(text("SHOW lock_timeout"))).scalar_one() == "7s"


async def test_statement_lock_wait_bounds_only_its_own_statement(requires_database: str) -> None:  # noqa: ARG001
    bound = statement_lock_wait(TimeoutProfile.ROOT_TURN_FENCE)
    inner = (
        select(func.current_setting("lock_timeout").label("lock_wait"))
        .where(bound.applied.is_not(None))
        .lateral("inner_bound")
    )
    probe = select(inner.c.lock_wait, bound.restore).select_from(bound.source.outerjoin(inner, true()))
    async with get_async_session() as session, session.begin():
        await session.execute(text("SELECT set_config('lock_timeout', '7s', true)"))
        inside, _ = (await session.execute(probe, bound.params)).one()
        assert inside == "5s"
        assert (await session.execute(text("SHOW lock_timeout"))).scalar_one() == "7s"


def test_statement_lock_wait_needs_a_lock_bound() -> None:
    with pytest.raises(ValueError, match="sets no lock bound"):
        statement_lock_wait(TimeoutProfile.FAST_READ)
