"""Tests open only databases the pytest session created, never one that already existed.

Production defect caught: ``tests/component/conftest.py`` bound the hard-coded
tenant ``contoso`` and ``tests/api/conftest.py`` used ``DATABASE_URL`` directly,
so running either suite with a developer's shell environment listed and deleted
``knowledge_bases`` rows in the live development tenant database.

``template1`` exists on every PostgreSQL server before any test session, so it
stands in for any pre-existing tenant database the environment might name.
"""

from __future__ import annotations

import os
import uuid

import asyncpg
import psycopg
import pytest
import sqlalchemy as sa
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from agentflow_core.database.connection import get_database, set_current_tenant
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from tests.fixtures.session_database import SESSION_TENANT, UnprovisionedDatabaseError

pytestmark = [pytest.mark.integration, pytest.mark.database]

_PRE_EXISTING_DATABASE = "template1"


def _pre_existing_url(drivername: str, database: str = _PRE_EXISTING_DATABASE) -> str:
    return (
        make_url(os.environ["DATABASE_URL"])
        .set(drivername=drivername, database=database)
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
    for database in dict.fromkeys((_PRE_EXISTING_DATABASE, "postgres", TenantProvisioner().admin_database)):
        monkeypatch.setenv("DATABASE_URL", _pre_existing_url("postgresql+asyncpg", database))
        monkeypatch.setenv("TENANT", database)
        set_current_tenant(database)

        with pytest.raises(UnprovisionedDatabaseError):
            db = await get_database()
            async with db.async_session_factory() as session:
                await session.scalar(sa.text("SELECT 1"))


async def test_direct_engines_and_drivers_to_a_pre_existing_database_are_refused(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
) -> None:
    database_names = dict.fromkeys((_PRE_EXISTING_DATABASE, "postgres", TenantProvisioner().admin_database))
    for database in database_names:
        engine = create_async_engine(_pre_existing_url("postgresql+asyncpg", database))
        try:
            with pytest.raises(UnprovisionedDatabaseError):
                async with engine.connect():
                    pass
        finally:
            await engine.dispose()

        with pytest.raises(UnprovisionedDatabaseError):
            await asyncpg.connect(_pre_existing_url("postgresql", database))
        with pytest.raises(UnprovisionedDatabaseError):
            await psycopg.AsyncConnection.connect(_pre_existing_url("postgresql", database))
        with pytest.raises(UnprovisionedDatabaseError):
            psycopg.connect(_pre_existing_url("postgresql", database))


async def test_tenant_provisioner_can_create_connect_to_and_drop_its_database(requires_database: str) -> None:
    provisioner = TenantProvisioner()
    tenant = f"guard-owned-{uuid.uuid4().hex[:12]}"
    created = False
    engine = None
    try:
        assert not await provisioner.database_exists(tenant)
        created = await provisioner.create_database(tenant)
        assert created

        engine = create_async_engine(provisioner._get_tenant_connection_string(tenant))
        async with engine.connect() as connection:
            assert await connection.scalar(sa.text("SELECT current_database()")) == tenant
    finally:
        if engine is not None:
            await engine.dispose()
        if created:
            result = await provisioner.deprovision_tenant(tenant, force=True, deprovision_s3_bucket=False)
            assert result.database_dropped
            assert not await provisioner.database_exists(tenant)
            with pytest.raises(UnprovisionedDatabaseError):
                await asyncpg.connect(provisioner._get_tenant_connection_string(tenant))
