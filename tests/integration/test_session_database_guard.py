"""Tests open only databases the pytest session created, never one that already existed.

Production defect caught: ``tests/component/conftest.py`` bound the hard-coded
tenant ``syncly`` and ``tests/api/conftest.py`` used ``DATABASE_URL`` directly,
so running either suite with a developer's shell environment listed and deleted
``knowledge_bases`` rows in the live development tenant database.

``template1`` exists on every PostgreSQL server before any test session, so it
stands in for any pre-existing tenant database the environment might name.
"""

from __future__ import annotations

import os

import asyncpg
import psycopg
import pytest
import sqlalchemy as sa
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from framework.database.connection import get_database, set_current_tenant
from tests.fixtures.session_database import SESSION_TENANT, UnprovisionedDatabaseError

pytestmark = [pytest.mark.integration, pytest.mark.database]

_PRE_EXISTING_DATABASE = "template1"


def _pre_existing_url(drivername: str) -> str:
    return (
        make_url(os.environ["DATABASE_URL"])
        .set(drivername=drivername, database=_PRE_EXISTING_DATABASE)
        .render_as_string(hide_password=False)
    )


async def test_session_database_is_the_one_the_session_created(requires_database: str) -> None:
    db = await get_database()
    async with db.async_session_factory() as session:
        current_database = await session.scalar(sa.text("SELECT current_database()"))

    assert (current_database, make_url(requires_database).database) == (SESSION_TENANT, SESSION_TENANT)


async def test_database_url_naming_a_pre_existing_database_is_refused_before_connecting(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", _pre_existing_url("postgresql+asyncpg"))
    monkeypatch.setenv("TENANT", _PRE_EXISTING_DATABASE)
    set_current_tenant(_PRE_EXISTING_DATABASE)

    with pytest.raises(UnprovisionedDatabaseError):
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.scalar(sa.text("SELECT 1"))


async def test_direct_engines_and_drivers_to_a_pre_existing_database_are_refused(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
) -> None:
    engine = create_async_engine(_pre_existing_url("postgresql+asyncpg"))
    try:
        with pytest.raises(UnprovisionedDatabaseError):
            async with engine.connect():
                pass
    finally:
        await engine.dispose()

    with pytest.raises(UnprovisionedDatabaseError):
        await asyncpg.connect(_pre_existing_url("postgresql"))
    with pytest.raises(UnprovisionedDatabaseError):
        await psycopg.AsyncConnection.connect(_pre_existing_url("postgresql"))
    with pytest.raises(UnprovisionedDatabaseError):
        psycopg.connect(_pre_existing_url("postgresql"))
