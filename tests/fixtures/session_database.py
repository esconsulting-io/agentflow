"""Tests connect only to PostgreSQL databases that this pytest process created.

``DATABASE_URL`` locates the PostgreSQL server; the database it names is never
opened. When it is set, ``provision_session_database`` creates a
``test-session-*`` database, applies the deployment migration plan and system
catalog sync to it, and points ``DATABASE_URL``, ``TENANT`` and the budget and
runtime-session test URLs at it before any test module is imported. It is
dropped at unconfigure.

``install_connection_guard`` wraps every asyncpg and psycopg connect in the
process (SQLAlchemy engines and pools go through them). A connect succeeds only
to a database this process created with ``TenantProvisioner.create_database``
(the session database and every ``processing-test-*``, ``isolation-*`` and
similar fixture database), or to the server's ``postgres`` maintenance
database, which the provisioner uses to create and drop those. Anything else - a developer's live
tenant, a pre-existing CI database, a hard-coded tenant name - raises
``UnprovisionedDatabaseError`` before a socket is opened.
"""

from __future__ import annotations

import asyncio
import functools
import os
from pathlib import Path
import subprocess
import sys
from typing import Any
import uuid

import asyncpg
import asyncpg.connection
import psycopg
from psycopg.conninfo import conninfo_to_dict
import pytest
from sqlalchemy.engine import make_url

from framework.database.tenant_provisioning import TenantProvisioner

SESSION_TENANT = f"test-session-{uuid.uuid4().hex[:12]}"

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MAINTENANCE_DATABASE = "postgres"
_provisioned_databases: set[str] = set()


class UnprovisionedDatabaseError(RuntimeError):
    """A test tried to open a database this pytest process did not create."""


def record_provisioned_database(database: str) -> None:
    """Admit a database this pytest process just created outside ``TenantProvisioner.create_database``."""
    _provisioned_databases.add(database)


def _require_provisioned(database: str | None) -> None:
    if database in _provisioned_databases or database == _MAINTENANCE_DATABASE:
        return
    raise UnprovisionedDatabaseError(
        f"Refusing to connect to database {database!r}: this pytest process did not create it. Tests may only "
        "open databases created through TenantProvisioner.create_database in this session; DATABASE_URL "
        "only locates the PostgreSQL server."
    )


def _asyncpg_database(dsn: str | None, kwargs: dict[str, Any]) -> str | None:
    return kwargs.get("database") or (make_url(dsn).database if dsn else None)


def install_connection_guard() -> None:
    original_asyncpg_connect = asyncpg.connection.connect

    @functools.wraps(original_asyncpg_connect)
    async def guarded_asyncpg_connect(dsn: str | None = None, **kwargs: Any) -> Any:
        _require_provisioned(_asyncpg_database(dsn, kwargs))
        return await original_asyncpg_connect(dsn, **kwargs)

    asyncpg.connect = guarded_asyncpg_connect
    asyncpg.connection.connect = guarded_asyncpg_connect

    for connection_class in (psycopg.Connection, psycopg.AsyncConnection):
        original_params = connection_class._get_connection_params.__func__

        def guarded_params(cls, conninfo: str, *, _original=original_params, **kwargs: Any) -> Any:
            _require_provisioned(conninfo_to_dict(conninfo, **kwargs).get("dbname"))
            return _original(cls, conninfo, **kwargs)

        connection_class._get_connection_params = classmethod(guarded_params)

    original_create_database = TenantProvisioner.create_database

    async def recording_create_database(self: TenantProvisioner, tenant: str) -> bool:
        created = await original_create_database(self, tenant)
        if created:
            _provisioned_databases.add(tenant)
        return created

    TenantProvisioner.create_database = recording_create_database


def _is_xdist_controller(config: pytest.Config) -> bool:
    return not hasattr(config, "workerinput") and bool(getattr(config.option, "numprocesses", None))


def provision_session_database(config: pytest.Config) -> None:
    """Create and migrate the session database, then aim the test environment at it."""
    server_url = os.environ.get("DATABASE_URL")
    if not server_url or _is_xdist_controller(config):
        return

    provisioner = TenantProvisioner()

    async def create_and_migrate() -> None:
        if not await provisioner.create_database(SESSION_TENANT):
            raise RuntimeError(f"Session database already exists: {SESSION_TENANT}")
        await provisioner.run_migrations(SESSION_TENANT)

    session_url = make_url(server_url).set(database=SESSION_TENANT)
    plain_session_url = session_url.set(drivername="postgresql").render_as_string(hide_password=False)
    try:
        asyncio.run(create_and_migrate())
        os.environ["DATABASE_URL"] = session_url.render_as_string(hide_password=False)
        os.environ["TENANT"] = SESSION_TENANT
        os.environ["BUDGET_TEST_DATABASE_URL"] = plain_session_url
        os.environ["RUNTIME_SESSION_TEST_DATABASE_URL"] = plain_session_url
        subprocess.run(
            [sys.executable, "scripts/sync_system_catalog.py"],
            cwd=_REPO_ROOT,
            env=os.environ.copy(),
            check=True,
        )
    except BaseException:
        # pytest does not unconfigure after a failed configure.
        drop_session_database()
        raise


def drop_session_database() -> None:
    if SESSION_TENANT not in _provisioned_databases:
        return
    result = asyncio.run(
        TenantProvisioner().deprovision_tenant(SESSION_TENANT, force=True, deprovision_s3_bucket=False)
    )
    if not result.database_dropped:
        raise RuntimeError(f"Session database was not dropped: {SESSION_TENANT}")
