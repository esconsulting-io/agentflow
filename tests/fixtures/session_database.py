"""Tests connect only to PostgreSQL databases that this pytest process created.

``DATABASE_URL`` locates the PostgreSQL server; the database it names is never
opened. When it is set, ``provision_session_database`` points ``DATABASE_URL``,
``TENANT`` and the budget and runtime-session test URLs at a ``test-session-*``
database before any test module is imported, and starts a child process that
creates it as a copy of the process's migrated template and applies the system
catalog sync. The child runs while pytest collects; ``await_session_database``
joins it before the first test. It is dropped at unconfigure.

The migrated template is a ``tenant-template-*`` database that runs the
deployment migration plan once per pytest process. Under pytest-xdist the
controller migrates one template for every worker instead
(``SHARED_TEMPLATE_ENV``): each worker clones its session database from it,
so the plan runs once per run and workers still share no data. ``clone_migrated_tenant``
gives every fixture that needs a fresh, migrated tenant a copy of it
(``CREATE DATABASE ... TEMPLATE``), so the migration plan is not replayed per
test. The template is dropped at unconfigure with the session database.

``install_connection_guard`` wraps the public asyncpg and psycopg connect
entrypoints in the process (SQLAlchemy engines and pools go through them). A
connect succeeds only to a database this process created with
``TenantProvisioner.create_database`` (the session database and every
``processing-test-*``, ``isolation-*`` and similar fixture database). The
provisioner's captured admin factories are private to its explicit create/drop
operations. Anything else - a developer's live tenant, a pre-existing CI
database, a hard-coded tenant name - raises ``UnprovisionedDatabaseError``
before a socket is opened.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
import functools
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import IO, Any
import uuid

import asyncpg
import asyncpg.connection
import psycopg
from psycopg import sql as psycopg_sql
from psycopg.conninfo import conninfo_to_dict
import pytest
from sqlalchemy.engine import make_url

from framework.database.tenant_provisioning import TenantProvisioner

SESSION_TENANT = f"test-session-{uuid.uuid4().hex[:12]}"

_REPO_ROOT = Path(__file__).resolve().parents[2]
_provisioned_databases: set[str] = set()
_migrated_template: str | None = None

# Under pytest-xdist the controller sets these before it starts the workers: the template it migrates once for
# every worker, and the file that reports whether that migration succeeded ("ok") or failed.
SHARED_TEMPLATE_ENV = "AGENTFLOW_TEST_SHARED_TEMPLATE"
SHARED_TEMPLATE_READY_ENV = "AGENTFLOW_TEST_SHARED_TEMPLATE_READY"
_SHARED_TEMPLATE_WAIT_SECONDS = 600


class UnprovisionedDatabaseError(RuntimeError):
    """A test tried to open a database this pytest process did not create."""


def record_provisioned_database(database: str) -> None:
    """Admit a database this pytest process just created outside ``TenantProvisioner.create_database``."""
    _provisioned_databases.add(database)


def _require_provisioned(database: str | None) -> None:
    if database in _provisioned_databases:
        return
    raise UnprovisionedDatabaseError(
        f"Refusing to connect to database {database!r}: this pytest process did not create it. Tests may only "
        "open databases created through TenantProvisioner.create_database in this session; DATABASE_URL "
        "only locates the PostgreSQL server."
    )


def _asyncpg_database(dsn: str | None, kwargs: dict[str, Any]) -> str | None:
    return kwargs.get("database") or (make_url(dsn).database if dsn else None)


def _psycopg_database(conninfo: str, kwargs: dict[str, Any]) -> str | None:
    return conninfo_to_dict(conninfo, **kwargs).get("dbname")


def install_connection_guard() -> None:
    original_asyncpg_connect = asyncpg.connection.connect

    @functools.wraps(original_asyncpg_connect)
    async def guarded_asyncpg_connect(dsn: str | None = None, **kwargs: Any) -> Any:
        _require_provisioned(_asyncpg_database(dsn, kwargs))
        return await original_asyncpg_connect(dsn, **kwargs)

    asyncpg.connect = guarded_asyncpg_connect
    asyncpg.connection.connect = guarded_asyncpg_connect

    original_psycopg_connect = psycopg.connect

    @functools.wraps(original_psycopg_connect)
    def guarded_psycopg_connect(conninfo: str = "", **kwargs: Any) -> Any:
        _require_provisioned(_psycopg_database(conninfo, kwargs))
        return original_psycopg_connect(conninfo, **kwargs)

    psycopg.connect = guarded_psycopg_connect

    def guarded_class_connect(original_connect: Any) -> classmethod:
        @functools.wraps(original_connect)
        def guarded_connect(cls, conninfo: str = "", **kwargs: Any) -> Any:
            _require_provisioned(_psycopg_database(conninfo, kwargs))
            return original_connect(cls, conninfo, **kwargs)

        return classmethod(guarded_connect)

    for connection_class in (psycopg.Connection, psycopg.AsyncConnection):
        connection_class.connect = guarded_class_connect(connection_class.connect.__func__)

    original_create_database = TenantProvisioner.create_database
    original_deprovision_tenant = TenantProvisioner.deprovision_tenant

    async def recording_create_database(self: TenantProvisioner, tenant: str) -> bool:
        created = await original_create_database(self, tenant)
        if created:
            _provisioned_databases.add(tenant)
        return created

    async def recording_deprovision_tenant(self: TenantProvisioner, tenant: str, *args: Any, **kwargs: Any) -> Any:
        result = await original_deprovision_tenant(self, tenant, *args, **kwargs)
        if result.database_dropped:
            _provisioned_databases.discard(tenant)
        return result

    TenantProvisioner.create_database = recording_create_database
    TenantProvisioner.deprovision_tenant = recording_deprovision_tenant


async def _create_migrated_database(template: str) -> None:
    """Create ``template`` and run the deployment migration plan in it; drop it if migrating fails."""
    provisioner = TenantProvisioner()
    if not await provisioner.create_database(template):
        raise RuntimeError(f"Tenant template database already exists: {template}")
    try:
        await provisioner.run_migrations(template)
    except BaseException:
        await _drop_database(template)
        raise


async def _migrated_template_database() -> str:
    """Create and migrate this process's template database on first use."""
    global _migrated_template
    if _migrated_template is not None:
        return _migrated_template
    template = f"tenant-template-{uuid.uuid4().hex[:12]}"
    await _create_migrated_database(template)
    _migrated_template = template
    return template


async def clone_migrated_tenant(tenant: str) -> None:
    """Create ``tenant`` as a copy of this process's migrated template and admit it to the guard."""
    await _clone_database(tenant, await _migrated_template_database())


async def _clone_database(tenant: str, template: str) -> None:
    connection = await TenantProvisioner()._connect_admin_database()
    try:
        await connection.execute(
            psycopg_sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                psycopg_sql.Identifier(tenant), psycopg_sql.Identifier(template)
            )
        )
        record_provisioned_database(tenant)
    finally:
        await connection.close()


@asynccontextmanager
async def prepared_template(
    prepare: Callable[[str], Awaitable[None]],
) -> AsyncIterator[Callable[[str], Awaitable[None]]]:
    """Cache only a disconnected source database. Never hand its name to a test."""
    template: str | None = None

    async def clone(tenant: str) -> None:
        nonlocal template
        if template is None:
            candidate = f"catalog-template-{uuid.uuid4().hex[:12]}"
            await clone_migrated_tenant(candidate)
            try:
                await prepare(candidate)
            except BaseException:
                await _drop_database(candidate)
                raise
            # Keep the source outside the test connection guard after preparation.
            _provisioned_databases.discard(candidate)
            template = candidate
        await _clone_database(tenant, template)

    try:
        yield clone
    finally:
        if template is not None:
            await _drop_database(template)


async def _drop_database(database: str) -> None:
    result = await TenantProvisioner().deprovision_tenant(database, force=True, deprovision_s3_bucket=False)
    if not result.database_dropped:
        raise RuntimeError(f"Test database was not dropped: {database}")


def _is_xdist_controller(config: pytest.Config) -> bool:
    return not hasattr(config, "workerinput") and bool(getattr(config.option, "numprocesses", None))


def _session_environment(server_url: str, session: str) -> dict[str, str]:
    """The variables that aim the test environment at the ``session`` database on ``server_url``'s server."""
    session_url = make_url(server_url).set(database=session)
    plain_session_url = session_url.set(drivername="postgresql").render_as_string(hide_password=False)
    return {
        "DATABASE_URL": session_url.render_as_string(hide_password=False),
        "TENANT": session,
        "BUDGET_TEST_DATABASE_URL": plain_session_url,
        "RUNTIME_SESSION_TEST_DATABASE_URL": plain_session_url,
    }


@dataclass
class _PendingProvision:
    process: subprocess.Popen[bytes]
    template: str
    log: IO[bytes]
    # The controller's template, shared by every xdist worker: the worker clones it but never drops it.
    shared_template: bool = False
    started: float = 0.0


_pending_provision: _PendingProvision | None = None


@dataclass
class _SharedTemplateBuild:
    process: subprocess.Popen[bytes]
    template: str
    ready: Path


_shared_template_build: _SharedTemplateBuild | None = None


def _start_shared_template(config: pytest.Config) -> None:
    """On the xdist controller, start migrating the one template every worker clones its session database from.

    The controller runs no tests. Workers inherit ``SHARED_TEMPLATE_ENV`` and ``SHARED_TEMPLATE_READY_ENV`` when
    they start, and each worker's provisioning child waits for the ready file while the worker collects.
    """
    global _shared_template_build
    if config.option.collectonly:
        return
    template = f"tenant-template-{uuid.uuid4().hex[:12]}"
    ready = Path(tempfile.gettempdir()) / f"{template}.ready"
    ready.unlink(missing_ok=True)
    os.environ[SHARED_TEMPLATE_ENV] = template
    os.environ[SHARED_TEMPLATE_READY_ENV] = str(ready)
    process = subprocess.Popen(
        [sys.executable, "-m", "tests.fixtures.session_database", "--shared-template", template, str(ready)],
        cwd=_REPO_ROOT,
        env=dict(os.environ),
        stdin=subprocess.DEVNULL,
    )
    _shared_template_build = _SharedTemplateBuild(process=process, template=template, ready=ready)


def _drop_shared_template() -> None:
    """On the xdist controller, drop the shared template once every worker has finished."""
    global _shared_template_build
    build = _shared_template_build
    if build is None:
        return
    _shared_template_build = None
    build.process.wait()
    try:
        if build.ready.read_text(encoding="utf-8") == "ok":
            asyncio.run(_drop_database(build.template))
    finally:
        build.ready.unlink(missing_ok=True)


def provision_session_database(config: pytest.Config) -> None:
    """Start building the session database, then aim the test environment at it.

    Migrating the template and syncing the system catalog take tens of seconds,
    almost all of it in subprocesses, and collection does not need the
    database. A child process (``_provision_main``) does that work while this
    process collects; ``await_session_database`` joins it before the first test.
    """
    global _pending_provision
    server_url = os.environ.get("DATABASE_URL")
    if not server_url:
        return
    if _is_xdist_controller(config):
        _start_shared_template(config)
        return

    # Collection must expose the same fixture URLs and parametrization as an
    # executing worker. No test will run, so there is no database to create.
    provision_environment = dict(os.environ)
    os.environ.update(_session_environment(server_url, SESSION_TENANT))
    if config.option.collectonly:
        return
    mutation = config.pluginmanager.hasplugin("scripts.mutation_probe")
    if mutation:
        Path(os.environ["MUTATION_SESSION"]).write_text(SESSION_TENANT)
    shared_template = os.environ.get(SHARED_TEMPLATE_ENV) if mutation or hasattr(config, "workerinput") else None
    if shared_template:
        template = shared_template
        arguments = ["--from-shared", shared_template, SESSION_TENANT]
    else:
        template = f"tenant-template-{uuid.uuid4().hex[:12]}"
        arguments = [template, SESSION_TENANT]
    log = tempfile.TemporaryFile()  # noqa: SIM115 - closed by await_session_database
    process = subprocess.Popen(
        [sys.executable, "-m", "tests.fixtures.session_database", *arguments],
        cwd=_REPO_ROOT,
        env=provision_environment,
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    _pending_provision = _PendingProvision(
        process=process, template=template, log=log, shared_template=bool(shared_template), started=time.monotonic()
    )


def await_session_database() -> None:
    """Wait for the child that builds the session database and admit its databases to the guard."""
    global _migrated_template, _pending_provision
    pending = _pending_provision
    if pending is None:
        return
    _pending_provision = None
    with pending.log:
        join = time.monotonic()
        returncode = pending.process.wait()
        if "MUTATION_SESSION" in os.environ:
            os.environ["MUTATION_DB_JOIN"] = str(time.monotonic() - join)
            os.environ["MUTATION_DB_PREP"] = str(time.monotonic() - pending.started)
        if returncode != 0:
            pending.log.seek(0)
            output = pending.log.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Building the test session database failed (exit {returncode}):\n{output}")
    _migrated_template = pending.template
    _provisioned_databases.add(SESSION_TENANT)
    if not pending.shared_template:
        _provisioned_databases.add(pending.template)


async def _provision(template: str, session: str) -> None:
    """Create and migrate ``template``, then create ``session`` as a copy of it; drop both on failure."""
    global _migrated_template
    await _create_migrated_database(template)
    _provisioned_databases.add(template)
    try:
        _migrated_template = template
        await clone_migrated_tenant(session)
    except BaseException:
        await _drop_provisioned(template, session)
        raise


async def _drop_provisioned(*databases: str) -> None:
    for database in databases:
        if database in _provisioned_databases:
            await _drop_database(database)


def _provision_main(template: str, session: str) -> None:
    """Build the session database in a child process: run by ``provision_session_database``."""
    asyncio.run(_provision(template, session))
    _sync_session_catalog(session, template)


def _build_shared_template_main(template: str, ready: Path) -> None:
    """Migrate the template every xdist worker clones, then report the outcome in ``ready``."""
    staging = ready.with_name(ready.name + ".tmp")
    started = time.monotonic()
    try:
        asyncio.run(_create_migrated_database(template))
    except BaseException as error:
        staging.write_text(f"failed: {error!r}", encoding="utf-8")
        staging.replace(ready)
        raise
    staging.write_text("ok", encoding="utf-8")
    staging.replace(ready)
    print(f"Shared template {template} migrated in {time.monotonic() - started:.1f} s", file=sys.stderr, flush=True)


def _clone_from_shared_main(template: str, session: str) -> None:
    """Build an xdist worker's session database as a copy of the controller's shared template."""
    global _migrated_template
    ready = Path(os.environ[SHARED_TEMPLATE_READY_ENV])
    deadline = time.monotonic() + _SHARED_TEMPLATE_WAIT_SECONDS
    while not ready.exists():
        if time.monotonic() > deadline:
            raise RuntimeError(f"The shared template {template} was not ready after {_SHARED_TEMPLATE_WAIT_SECONDS} s")
        time.sleep(0.2)
    outcome = ready.read_text(encoding="utf-8")
    if outcome != "ok":
        raise RuntimeError(f"Migrating the shared template {template} failed: {outcome}")
    _migrated_template = template
    asyncio.run(clone_migrated_tenant(session))
    _sync_session_catalog(session)


def _sync_session_catalog(session: str, *owned: str) -> None:
    """Apply the system catalog sync to ``session``; drop it and the ``owned`` databases if the sync fails."""
    server_url = os.environ["DATABASE_URL"]
    try:
        subprocess.run(
            [sys.executable, "scripts/sync_system_catalog.py"],
            cwd=_REPO_ROOT,
            env={
                **os.environ,
                **_session_environment(server_url, session),
                "PLATFORM_LLM_API_KEY_SOURCE": "environment",
                "OPENAI_API_KEY": "dummy-openai-key-for-testing",
            },
            check=True,
        )
    except BaseException:
        asyncio.run(_drop_provisioned(session, *owned))
        raise


def drop_session_database() -> None:
    """Drop the session database and the migrated template, whichever this process created."""
    _drop_shared_template()
    if _pending_provision is not None:
        # Collection failed before the first test; the child still owns the databases until it exits.
        try:
            await_session_database()
        except RuntimeError:
            return
    for database in (SESSION_TENANT, _migrated_template):
        if database in _provisioned_databases:
            asyncio.run(_drop_database(database))


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["--shared-template", template, ready]:
            _build_shared_template_main(template, Path(ready))
        case ["--from-shared", template, session]:
            _clone_from_shared_main(template, session)
        case [template, session]:
            _provision_main(template, session)
        case arguments:
            raise SystemExit(f"Unexpected arguments: {arguments}")
