"""QRY-3: named timeout profiles apply transaction-locally on a real Postgres session."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from framework.database.bounded_transaction import TimeoutProfile, bounded_transaction, lock_wait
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

        async with bounded_transaction(session, TimeoutProfile.OWNED_WRITE):
            inside = tuple((await session.execute(_SETTINGS)).one())
        assert inside == ("10s", "5s", "10s")

        # A profile that leaves a setting unset keeps that setting's session value.
        async with bounded_transaction(session, TimeoutProfile.QUEUE_CLAIM):
            claim = tuple((await session.execute(_SETTINGS)).one())
        assert claim == (before[0], "2s", before[2])

        assert tuple((await session.execute(_SETTINGS)).one()) == before


async def test_joining_a_caller_transaction_keeps_it_open(requires_database: str) -> None:  # noqa: ARG001
    async with get_async_session() as session, session.begin():
        async with bounded_transaction(session, TimeoutProfile.FAST_READ):
            assert (await session.execute(text("SELECT current_setting('statement_timeout')"))).scalar() == "2s"
        assert session.in_transaction()


def test_every_profile_has_distinct_bounds() -> None:
    # Enum members with equal values alias each other, which would silently merge two profiles.
    assert len({profile.value for profile in TimeoutProfile}) == len(TimeoutProfile.__members__)


async def test_lock_wait_bounds_then_restores_the_previous_lock_timeout(requires_database: str) -> None:  # noqa: ARG001
    async with get_async_session() as session, session.begin():
        await session.execute(text("SELECT set_config('lock_timeout', '7s', true)"))
        async with lock_wait(session, 1.5):
            assert (await session.execute(text("SHOW lock_timeout"))).scalar_one() == "1500ms"
        assert (await session.execute(text("SHOW lock_timeout"))).scalar_one() == "7s"
