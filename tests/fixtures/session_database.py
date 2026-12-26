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
controller builds one migrated template and one copy of it with the system
catalog synced (``SHARED_TEMPLATE_ENV``, ``SHARED_SESSION_ENV``): each worker
clones its session database from that copy, so both steps run once per run and
workers still share no data. ``make test-changed`` names both databases, records
what they are built from and keeps them for its next run (``KEEP_SHARED_ENV``). ``clone_migrated_tenant``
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
from collections.abc import AsyncIterator, Awaitable, Callable, Hashable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import functools
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import time
from typing import IO, Any, cast
import uuid

import asyncpg
import asyncpg.connection
import psycopg
from psycopg import sql as psycopg_sql
from psycopg.conninfo import conninfo_to_dict
import pytest
from sqlalchemy import event as sa_event, util as sa_util
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker

from agentflow_core.database import connection as tenant_connection
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.database.tenant_provisioning import TenantProvisioner

# The mutation gate (scripts/mutation_gate.py) builds each suite's session database itself, in a process forked after
# third-party imports, and names it, with the file that reports whether it is ready, before this module is imported.
PREPARED_SESSION_ENV = "AGENTFLOW_TEST_PREPARED_SESSION"
PREPARED_SESSION_READY_ENV = "AGENTFLOW_TEST_PREPARED_SESSION_READY"

SESSION_TENANT = os.environ.get(PREPARED_SESSION_ENV) or f"test-session-{uuid.uuid4().hex[:12]}"

_REPO_ROOT = Path(__file__).resolve().parents[2]
_provisioned_databases: set[str] = set()
_migrated_template: str | None = None

# Under pytest-xdist the controller sets these before it starts the workers: the template it migrates once for
# every worker, the copy of it with the system catalog synced that workers clone their session databases from, and
# the file that reports whether building them succeeded ("ok") or failed.
SHARED_TEMPLATE_ENV = "AGENTFLOW_TEST_SHARED_TEMPLATE"
SHARED_SESSION_ENV = "AGENTFLOW_TEST_SHARED_SESSION"
# Set by scripts/local_tests/run.py with both names above: use databases of these names that already exist, and leave
# them for the next run. The names must change whenever what the databases are built from changes, so each build
# records the files it reads: processes that find recorded_inputs/ on PYTHONPATH write to the directory named here.
KEEP_SHARED_ENV = "AGENTFLOW_TEST_KEEP_SHARED"
BUILD_INPUTS_ENV = "AGENTFLOW_TEST_BUILD_INPUTS"
SHARED_TEMPLATE_READY_ENV = "AGENTFLOW_TEST_SHARED_TEMPLATE_READY"
# The controller also names, but does not build, the database at an old migration revision that workers share; see
# tests/fixtures/migration_history.py. It drops the database, if a worker built it, at the end of the run.
SHARED_HISTORY_ENV = "AGENTFLOW_TEST_SHARED_HISTORY"
_SHARED_TEMPLATE_WAIT_SECONDS = 600


# Databases a rollback scope currently owns, and the one whose outer connection is being opened in this context.
_scoped_databases: set[str] = set()
_outer_connect: ContextVar[str | None] = ContextVar("rollback_outer_connect", default=None)


class UnprovisionedDatabaseError(RuntimeError):
    """A test tried to open a database this pytest process did not create."""


def record_provisioned_database(database: str) -> None:
    """Admit a database this pytest process just created outside ``TenantProvisioner.create_database``."""
    _provisioned_databases.add(database)


def _require_provisioned(database: str | None) -> None:
    if database in _scoped_databases and _outer_connect.get() != database:
        raise RollbackIsolationError(
            f"Refusing a second connection to {database!r}: a rollback scope owns it, and only the scope's outer "
            "transaction is rolled back, so anything this connection commits would reach the next test. A test that "
            "opens its own engine or connection runs on a cloned database (owned_tenant's default)."
        )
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
        # A template must have no sessions. Nothing uses it after migrating, but a connection pooler such as the budget
        # lab's PgBouncer keeps its idle server connection open; close it.
        await connection.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
            (template,),
        )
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
    async with prepared_templates() as clone_prepared:
        yield lambda tenant: clone_prepared(prepare, prepare, tenant)


@asynccontextmanager
async def prepared_templates() -> AsyncIterator[
    Callable[[Hashable, Callable[[str], Awaitable[None]], str], Awaitable[None]]
]:
    """Like ``prepared_template`` for several sources: ``clone(key, prepare, tenant)`` prepares one per ``key``.

    The sources outlive the event loop of the test that first asked for one, so nothing here may stay open on it.
    """
    templates: dict[Hashable, str] = {}

    async def clone(key: Hashable, prepare: Callable[[str], Awaitable[None]], tenant: str) -> None:
        if key not in templates:
            candidate = f"catalog-template-{uuid.uuid4().hex[:12]}"
            await clone_migrated_tenant(candidate)
            try:
                await prepare(candidate)
            except BaseException:
                await _drop_database(candidate)
                raise
            # Keep the source outside the test connection guard after preparation.
            _provisioned_databases.discard(candidate)
            templates[key] = candidate
        await _clone_database(tenant, templates[key])

    try:
        yield clone
    finally:
        for template in templates.values():
            await _drop_database(template)


async def _drop_database(database: str) -> None:
    result = await TenantProvisioner().deprovision_tenant(database, force=True, deprovision_s3_bucket=False)
    if not result.database_dropped:
        raise RuntimeError(f"Test database was not dropped: {database}")


# --- Outer-transaction rollback isolation -------------------------------------------------------------------------
#
# A rollback base is a physical database this process created and prepared once: a copy of the migrated template
# plus whatever seed data its ``prepare`` committed. ``rollback_scope(base, tenant)`` renames the base to the test's
# own tenant name (``ALTER DATABASE ... RENAME`` touches only the catalog), so the database-per-tenant invariant
# ``current_database() == tenant`` holds and every tenant-keyed cache or Redis key stays unique per test. Every session
# the application opens for that tenant then runs inside one outer transaction: sessions join it as SAVEPOINTs
# (``join_transaction_mode="create_savepoint"``), a test observes its own commits, and the scope ends with one
# ``ROLLBACK``. The next scope on the base sees exactly the prepared state.
#
# Layers, bottom up: the migrated template; a base (``empty_rollback_base()`` per process, or a module/session
# ``prepared_rollback_base(prepare)`` holding committed seed data); one ``rollback_scope`` per test.

# What a rollback scope does not preserve, so a module opts in only when none of its tests depends on it:
#   - ``now()`` / ``CURRENT_TIMESTAMP`` is the outer transaction's start time for the whole test, so rows written in
#     sequence get equal timestamps and anything ordered or expired by them is no longer exercised.
#   - Nothing really commits: locks are held until the test ends, and a test's own ``COMMIT``/``ROLLBACK`` on the raw
#     driver connection ends the outer transaction (the scope then fails and poisons its base).
#   - ``SET LOCAL`` survives ``RELEASE SAVEPOINT`` until the session ends (the scope runs ``RESET ALL`` then), and the
#     isolation level cannot change: ``isolation_level`` execution options are ignored and a raw
#     ``SET TRANSACTION ISOLATION LEVEL`` fails.
#   - One connection serves the tenant: sessions of concurrent tasks take turns, so lock contention, row-lock waits and
#     cross-transaction visibility cannot be tested, and statement or pool-checkout counts include SAVEPOINTs.
#   - A second connection (its own engine, asyncpg/psycopg connection or process) is refused, because its commits
#     would reach the next test; DDL and migrations would leak the same way.


class RollbackIsolationError(RuntimeError):
    """A rollback scope lost its outer transaction, so writes may have reached the base database."""


@dataclass
class RollbackBase:
    """A prepared database that rollback scopes take turns on. ``name`` follows the scope that last renamed it."""

    name: str
    # Set from the start of a scope's cleanup until its rollback and sequence restore succeeded. It stays set when the
    # outer transaction ended early or the cleanup failed: the base may differ from its prepared state, so nothing
    # reuses it.
    poisoned: bool = False
    in_scope: bool = False
    # The prepared position of every sequence, read before the first scope. ``nextval`` is not transactional, so
    # each scope puts them back after its rollback.
    sequences: tuple[list[str], list[int], list[bool]] | None = None


# How long a session waits for another task's session on the same outer connection before the scope reports it.
_OUTER_CONNECTION_WAIT_SECONDS = 30.0


class _OuterConnectionGate:
    """Give one task at a time the outer connection, so SAVEPOINTs always nest in strict LIFO order.

    Sessions of the task that holds the gate nest freely (a nested lease is LIFO within its task). A session of
    another task waits until the holder's outermost session ends, as it would wait for a pooled connection.
    """

    def __init__(self) -> None:
        self._holder: asyncio.Task[Any] | None = None
        self._depth = 0
        self._released = asyncio.Condition()

    @asynccontextmanager
    async def hold(self) -> AsyncIterator[bool]:
        """Hold the connection for this task; yield whether this is the task's outermost session."""
        task = asyncio.current_task()
        if self._holder is not task:
            async with self._released:
                try:
                    await asyncio.wait_for(
                        self._released.wait_for(lambda: self._holder is None), _OUTER_CONNECTION_WAIT_SECONDS
                    )
                except TimeoutError:
                    raise RollbackIsolationError(
                        f"A session waited {_OUTER_CONNECTION_WAIT_SECONDS:.0f} s for the rollback scope's connection "
                        f"while task {self._holder.get_name() if self._holder else None!r} held it. A test whose "
                        "concurrent tasks hold sessions across each other runs on a cloned database."
                    ) from None
                self._holder = task
        self._depth += 1
        try:
            yield self._depth == 1
        finally:
            self._depth -= 1
            if self._depth == 0:
                async with self._released:
                    self._holder = None
                    self._released.notify_all()


class RollbackSessionPool(PostgreSQLSessionPool):
    """A tenant database whose sessions are SAVEPOINTs inside one test's outer transaction.

    ``engine`` is the outer connection, so the canonical-session check (``session.bind is database.engine``) holds for
    its sessions. Closing it, as registry eviction and ``close_database()`` do, leaves the outer transaction alone:
    committed work stays visible to the next session until the scope rolls back.
    """

    def __init__(self, config: Any, route: _OuterRoute):
        super().__init__(config)
        self._route = route

    async def initialize(self) -> None:
        route = self._route
        self.engine = cast(Any, route.connection)
        sessions = async_sessionmaker(
            bind=route.connection,
            class_=AsyncSession,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )

        @asynccontextmanager
        async def session() -> AsyncIterator[AsyncSession]:
            async with route.gate.hold() as outermost:
                async with sessions() as opened:
                    yield opened
                if outermost:
                    # A pooled connection's transaction ends with its session, and its SET LOCAL settings (the
                    # bounded-transaction timeouts) with it. RELEASE SAVEPOINT keeps them, so drop them here.
                    await route.connection.exec_driver_sql("RESET ALL")

        self.async_session_factory = session

    async def close(self) -> None:
        self.engine = None
        self._async_session_factory = None


@dataclass
class _OuterRoute:
    connection: AsyncConnection
    gate: _OuterConnectionGate


# Tenant name -> the outer-transaction connection its sessions join, read by the routing tenant-database factory.
_rollback_routes: dict[str, _OuterRoute] = {}
_rollback_router_installed = False
# Every base this process created and has not dropped, so unconfigure can drop whatever is left.
_rollback_bases: list[RollbackBase] = []
# This process's unseeded base: migrated, empty catalog. Created on first use, dropped at unconfigure.
_empty_rollback_base: RollbackBase | None = None


def _install_rollback_router() -> None:
    """Serve rollback-scoped tenants from their outer transaction; every other tenant keeps its own pool."""
    global _rollback_router_installed
    if _rollback_router_installed:
        return
    registry = tenant_connection._tenant_database_registry
    create_database = registry._create_database

    def create_routed_database(tenant: str) -> Any:
        route = _rollback_routes.get(tenant)
        if route is None:
            return create_database(tenant)
        return RollbackSessionPool(_tenant_config(tenant), route)

    registry._create_database = create_routed_database
    _rollback_router_installed = True


_SEQUENCE_POSITIONS = (
    "SELECT array_agg(format('%I.%I', schemaname, sequencename) ORDER BY schemaname, sequencename), "
    "array_agg(coalesce(last_value, start_value) ORDER BY schemaname, sequencename), "
    "array_agg(last_value IS NOT NULL ORDER BY schemaname, sequencename) "
    "FROM pg_sequences WHERE schemaname NOT IN ('pg_catalog', 'information_schema')"
)


async def _record_sequences(base: RollbackBase, raw: Any) -> None:
    """Read the prepared position of every sequence once, before the base's first scope can advance one."""
    if base.sequences is None:
        names, values, called = await raw.fetchrow(_SEQUENCE_POSITIONS)
        base.sequences = (names or [], values or [], called or [])


async def _restore_sequences(base: RollbackBase, raw: Any) -> None:
    """Put every sequence back where the prepared base left it: ``nextval`` survives ROLLBACK."""
    assert base.sequences is not None
    names, values, called = base.sequences
    await raw.execute(
        "SELECT setval(name::regclass, value, called) FROM unnest($1::text[], $2::bigint[], $3::bool[]) "
        "AS s(name, value, called)",
        names,
        values,
        called,
    )


def _keep_outer_isolation(dialect: Any) -> None:
    """Let SAVEPOINT sessions ask for an isolation level, which the open outer transaction can no longer change.

    Production read paths open ``isolation_level="REPEATABLE READ"`` sessions for a consistent snapshot. Every session
    of a scope shares one connection, so no other transaction writes between their reads and the snapshot they ask
    for holds; a test that needs a concurrent writer is a ``concurrency`` opt-out and runs on a cloned database.
    """
    set_options = dialect.set_connection_execution_options

    def set_options_except_isolation(connection: Any, options: dict[str, Any]) -> None:
        set_options(connection, {key: value for key, value in options.items() if key != "isolation_level"})

    dialect.set_connection_execution_options = set_options_except_isolation


def _keep_outer_connection_on_cancel(context: Any) -> None:
    """Keep the outer connection when a task is cancelled during a statement, as a pool keeps its other connections.

    SQLAlchemy invalidates (closes) a connection whose statement an exit exception interrupted. In a pool that loses
    one connection; here it would end the test's outer transaction. asyncpg cancels the statement server-side and
    waits for the server before the next one, and the cancelled session rolls back to its SAVEPOINT, so the outer
    transaction stays usable.
    """
    if sa_util.is_exit_exception(context.original_exception):
        context.is_disconnect = False
        context.invalidate_pool_on_disconnect = False


def _tenant_config(tenant: str) -> Any:
    return tenant_connection.parse_database_url(tenant_connection._build_tenant_database_url(tenant))


async def _detach_tenant(tenant: str) -> None:
    database = tenant_connection._tenant_database_registry.detach_for_testing(tenant)
    if database is not None:
        await database.close()


async def _rename_database(old: str, new: str) -> None:
    """Rename ``old`` to ``new`` after closing any session still open on it, and move its guard admission."""
    connection = await TenantProvisioner()._connect_admin_database()
    try:
        # A test's background work can outlive it, as with dropping a cloned database (deprovision force=True).
        await connection.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
            (old,),
        )
        await connection.execute(
            psycopg_sql.SQL("ALTER DATABASE {} RENAME TO {}").format(
                psycopg_sql.Identifier(old), psycopg_sql.Identifier(new)
            )
        )
    finally:
        await connection.close()
    _provisioned_databases.discard(old)
    _provisioned_databases.add(new)


async def create_rollback_base(prepare: Callable[[str], Awaitable[None]] | None = None) -> RollbackBase:
    """Create a base: a copy of the migrated template, then ``prepare(name)`` commits its seed data.

    The caller owns the base and drops it with ``drop_rollback_base``.
    """
    base = RollbackBase(name=f"rollback-base-{uuid.uuid4().hex[:12]}")
    await clone_migrated_tenant(base.name)
    _rollback_bases.append(base)
    if prepare is not None:
        try:
            await prepare(base.name)
        except BaseException:
            await _detach_tenant(base.name)
            await drop_rollback_base(base)
            raise
        await _detach_tenant(base.name)
    return base


async def drop_rollback_base(base: RollbackBase) -> None:
    if base in _rollback_bases:
        _rollback_bases.remove(base)
    await _drop_database(base.name)


async def empty_rollback_base() -> RollbackBase:
    """This process's unseeded base (migrated, empty catalog); replaced if a scope poisoned it."""
    global _empty_rollback_base
    if _empty_rollback_base is not None and _empty_rollback_base.poisoned:
        await drop_rollback_base(_empty_rollback_base)
        _empty_rollback_base = None
    if _empty_rollback_base is None:
        _empty_rollback_base = await create_rollback_base()
    return _empty_rollback_base


@asynccontextmanager
async def prepared_rollback_base(
    prepare: Callable[[str], Awaitable[None]],
) -> AsyncIterator[Callable[[], Awaitable[RollbackBase]]]:
    """Yield ``base()``: a base seeded by ``prepare`` on its first call, dropped when the block exits.

    For module- or session-scoped seed data every test of the scope reads beneath its own rollback. ``prepare`` runs
    lazily inside the first test that asks for the base, so it sees that test's environment, and runs again only if
    a scope poisoned the base. ``prepare`` receives the database name and must commit what it seeds.
    """
    base: RollbackBase | None = None

    async def get_base() -> RollbackBase:
        nonlocal base
        if base is not None and base.poisoned:
            await drop_rollback_base(base)
            base = None
        if base is None:
            base = await create_rollback_base(prepare)
        return base

    try:
        yield get_base
    finally:
        if base is not None:
            await drop_rollback_base(base)


@asynccontextmanager
async def rollback_scope(base: RollbackBase, tenant: str) -> AsyncIterator[str]:
    """Rename ``base`` to ``tenant`` and serve ``tenant`` from one outer transaction on it, then roll it back.

    Every session the application opens for ``tenant`` joins the outer transaction as a SAVEPOINT, so the block sees
    its own commits and nothing reaches ``base``. If the outer transaction ended inside the block (a raw ``COMMIT``,
    a lost connection), the scope raises ``RollbackIsolationError``. ``base`` is then poisoned and never reused, as it
    is when any step of the cleanup fails.
    """
    if base.poisoned:
        raise RollbackIsolationError(f"Rollback base {base.name!r} is poisoned; ask its fixture for a fresh one")
    if base.in_scope:
        raise RuntimeError(f"Rollback base {base.name!r} already serves a scope")
    base.in_scope = True
    try:
        await _rename_database(base.name, tenant)
        base.name = tenant
        _install_rollback_router()
        pool = PostgreSQLSessionPool(_tenant_config(tenant))
        await pool.initialize()
        try:
            assert pool.engine is not None
            _keep_outer_isolation(pool.engine.sync_engine.dialect)
            sa_event.listen(pool.engine.sync_engine, "handle_error", _keep_outer_connection_on_cancel)
            _scoped_databases.add(tenant)
            opening = _outer_connect.set(tenant)
            try:
                connection = await pool.engine.connect()
            finally:
                _outer_connect.reset(opening)
            try:
                outer = await connection.begin()
                # The asyncpg dialect opens the transaction at the first statement; open it now, so a raw ``COMMIT``
                # anywhere in the test is visible as a connection no longer in a transaction.
                await connection.exec_driver_sql("SELECT 1")
                raw = (await connection.get_raw_connection()).driver_connection
                await _record_sequences(base, raw)
                _rollback_routes[tenant] = _OuterRoute(connection=connection, gate=_OuterConnectionGate())
                try:
                    yield tenant
                finally:
                    # Fail closed: the base is reusable only once the rollback and the sequence restore succeeded.
                    base.poisoned = True
                    _rollback_routes.pop(tenant, None)
                    await _detach_tenant(tenant)
                    if not outer.is_active or not raw.is_in_transaction():
                        # Replaces (and chains) any error of the test: its writes may have reached the base.
                        raise RollbackIsolationError(
                            f"The outer transaction for tenant {tenant!r} ended inside the test, so its writes may "
                            "have been committed. A test that must commit runs on a "
                            "cloned database."
                        )
                    await outer.rollback()
                    await _restore_sequences(base, raw)
                    base.poisoned = False
            finally:
                await connection.close()
        finally:
            _scoped_databases.discard(tenant)
            await pool.close()
    finally:
        base.in_scope = False


def _is_xdist_controller(config: pytest.Config) -> bool:
    return not hasattr(config, "workerinput") and bool(getattr(config.option, "numprocesses", None))


# The default pool keeps one connection and closes every burst connection on return, to bound what an idle fleet holds.
# A test process serves one tenant at a time, so it keeps more of the same 11: reconnecting for each burst was about
# 30% of a chat-turn test's CPU, mostly PostgreSQL password handshakes.
_POOL_ENVIRONMENT = {"DB_POOL_SIZE": "5", "DB_MAX_OVERFLOW": "6"}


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
    # The child building the session database, or None when ``ready`` reports on databases another process builds.
    process: subprocess.Popen[bytes] | None
    template: str
    log: IO[bytes] | None
    # The controller's template, shared by every xdist worker: the worker clones it but never drops it.
    shared_template: bool = False
    started: float = 0.0
    ready: Path | None = None
    # The controller's synced database to clone once ``ready`` reports it built.
    source: str | None = None


_pending_provision: _PendingProvision | None = None


@dataclass
class _SharedBuild:
    process: subprocess.Popen[bytes]
    databases: tuple[str, ...]
    history: str
    ready: Path
    keep: bool


_shared_build: _SharedBuild | None = None


def _start_shared_databases(config: pytest.Config) -> None:
    """On the xdist controller, start building the two databases every worker clones from.

    The controller runs no tests. Workers inherit the variables set here when they start, and each worker waits for
    the ready file once it has collected.
    """
    global _shared_build
    if config.option.collectonly:
        return
    run = uuid.uuid4().hex[:12]
    keep = os.environ.get(KEEP_SHARED_ENV) == "1"
    if not keep:
        os.environ[SHARED_TEMPLATE_ENV] = f"tenant-template-{run}"
        os.environ[SHARED_SESSION_ENV] = f"session-source-{run}"
    template, source = os.environ[SHARED_TEMPLATE_ENV], os.environ[SHARED_SESSION_ENV]
    ready = Path(tempfile.gettempdir()) / f"shared-databases-{run}.ready"
    os.environ[SHARED_TEMPLATE_READY_ENV] = str(ready)
    os.environ[SHARED_HISTORY_ENV] = history = f"migration-history-{run}"
    environment = dict(os.environ)
    if BUILD_INPUTS_ENV in environment:
        recorder = str(_REPO_ROOT / "scripts/local_tests/recorded_inputs")
        environment["PYTHONPATH"] = os.pathsep.join(filter(None, (recorder, environment.get("PYTHONPATH"))))
    process = subprocess.Popen(
        [sys.executable, "-m", "tests.fixtures.session_database", "--shared", template, source, str(ready)],
        cwd=_REPO_ROOT,
        env=environment,
        stdin=subprocess.DEVNULL,
    )
    _shared_build = _SharedBuild(process=process, databases=(source, template), history=history, ready=ready, keep=keep)


def history_lock(history: str) -> Path:
    """The file a worker locks while it looks for or builds the run's shared ``history`` database."""
    return Path(tempfile.gettempdir()) / f"{history}.lock"


def _drop_shared_databases() -> None:
    """On the xdist controller, drop the shared databases once every worker has finished, unless they are kept."""
    global _shared_build
    build = _shared_build
    if build is None:
        return
    _shared_build = None
    build.process.wait()
    try:
        for database in (build.history, *(() if build.keep else build.databases)):
            # No worker may have needed the history, and a failed build may have got as far as the template.
            if asyncio.run(_database_exists(database)):
                asyncio.run(_drop_database(database))
    finally:
        history_lock(build.history).unlink(missing_ok=True)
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
        _start_shared_databases(config)
        return
    shared = hasattr(config, "workerinput")
    if not shared and os.environ.get(KEEP_SHARED_ENV) == "1":
        # A local run in one process: build the kept databases, then clone from them as a worker does.
        _start_shared_databases(config)
        shared = True

    # Collection must expose the same fixture URLs and parametrization as an
    # executing worker. No test will run, so there is no database to create.
    provision_environment = dict(os.environ)
    os.environ.update(_session_environment(server_url, SESSION_TENANT))
    for name, value in _POOL_ENVIRONMENT.items():
        os.environ.setdefault(name, value)
    if config.option.collectonly:
        return
    mutation = config.pluginmanager.hasplugin("scripts.mutation_probe")
    if mutation:
        Path(os.environ["MUTATION_SESSION"]).write_text(SESSION_TENANT)
    shared_template = os.environ.get(SHARED_TEMPLATE_ENV) if mutation or shared else None
    prepared = os.environ.get(PREPARED_SESSION_READY_ENV) if mutation else None
    if prepared and shared_template:
        _pending_provision = _PendingProvision(
            process=None,
            template=shared_template,
            log=None,
            shared_template=True,
            started=time.monotonic(),
            ready=Path(prepared),
        )
        return
    source = os.environ.get(SHARED_SESSION_ENV)
    if shared_template and source and not mutation:
        _pending_provision = _PendingProvision(
            process=None,
            template=shared_template,
            log=None,
            shared_template=True,
            started=time.monotonic(),
            ready=Path(os.environ[SHARED_TEMPLATE_READY_ENV]),
            source=source,
        )
        return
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
    join = time.monotonic()
    if pending.ready is not None:
        outcome = _wait_until_ready(pending.ready, f"The session database {SESSION_TENANT}")
        if outcome != "ok":
            raise RuntimeError(f"Building the test session database failed: {outcome}")
        if pending.source is not None:
            asyncio.run(_clone_database(SESSION_TENANT, pending.source))
    else:
        assert pending.process is not None and pending.log is not None
        with pending.log:
            returncode = pending.process.wait()
            if returncode != 0:
                pending.log.seek(0)
                output = pending.log.read().decode("utf-8", errors="replace")
                raise RuntimeError(f"Building the test session database failed (exit {returncode}):\n{output}")
    if "MUTATION_SESSION" in os.environ:
        os.environ["MUTATION_DB_JOIN"] = str(time.monotonic() - join)
        os.environ["MUTATION_DB_PREP"] = str(time.monotonic() - pending.started)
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


async def _database_exists(database: str) -> bool:
    connection = await TenantProvisioner()._connect_admin_database()
    try:
        cursor = await connection.execute("SELECT 1 FROM pg_database WHERE datname = %s", (database,))
        return await cursor.fetchone() is not None
    finally:
        await connection.close()


def _build_under_final_name(database: str, build: Callable[[str], None]) -> None:
    """Build ``database`` unless it exists. It gets its name once complete, so an interrupted build is never reused."""
    if asyncio.run(_database_exists(database)):
        return
    staging = f"building-{uuid.uuid4().hex[:12]}"
    build(staging)
    asyncio.run(_rename_database(staging, database))


def _build_shared_databases(template: str, source: str) -> None:
    """Build the migrated template, then a copy of it with the system catalog synced."""
    global _migrated_template

    def build_source(staging: str) -> None:
        asyncio.run(clone_migrated_tenant(staging))
        _sync_session_catalog(staging)

    inputs = os.environ.get(BUILD_INPUTS_ENV)
    if inputs:
        os.environ[BUILD_INPUTS_ENV] = f"{inputs}/template"
    _build_under_final_name(template, lambda staging: asyncio.run(_create_migrated_database(staging)))
    _migrated_template = template
    if inputs:
        os.environ[BUILD_INPUTS_ENV] = f"{inputs}/source"
    _build_under_final_name(source, build_source)


def _build_shared_main(template: str, ready: Path, build: Callable[[], None]) -> None:
    """Run ``build`` for the databases xdist workers clone, then report the outcome in ``ready``."""
    staging = ready.with_name(ready.name + ".tmp")
    started = time.monotonic()
    try:
        build()
    except BaseException as error:
        staging.write_text(f"failed: {error!r}", encoding="utf-8")
        staging.replace(ready)
        raise
    staging.write_text("ok", encoding="utf-8")
    staging.replace(ready)
    print(f"Shared template {template} ready in {time.monotonic() - started:.1f} s", file=sys.stderr, flush=True)


def _wait_until_ready(ready: Path, what: str) -> str:
    """Wait for the file that reports how building ``what`` ended, and return its outcome."""
    deadline = time.monotonic() + _SHARED_TEMPLATE_WAIT_SECONDS
    while not ready.exists():
        if time.monotonic() > deadline:
            raise RuntimeError(f"{what} was not ready after {_SHARED_TEMPLATE_WAIT_SECONDS} s")
        time.sleep(0.05)
    return ready.read_text(encoding="utf-8")


def _clone_from_shared_main(template: str, session: str) -> None:
    """Build an xdist worker's session database as a copy of the controller's shared template."""
    global _migrated_template
    outcome = _wait_until_ready(Path(os.environ[SHARED_TEMPLATE_READY_ENV]), f"The shared template {template}")
    if outcome != "ok":
        raise RuntimeError(f"Migrating the shared template {template} failed: {outcome}")
    _migrated_template = template
    asyncio.run(clone_migrated_tenant(session))
    _sync_session_catalog(session)


def _sync_environment(session: str) -> dict[str, str]:
    """The variables the system catalog sync of ``session`` runs with, on top of this process's environment."""
    return {
        **_session_environment(os.environ["DATABASE_URL"], session),
        "PLATFORM_LLM_API_KEY_SOURCE": "environment",
        "OPENAI_API_KEY": "dummy-openai-key-for-testing",
    }


def _sync_session_catalog(session: str, *owned: str) -> None:
    """Apply the system catalog sync to ``session``; drop it and the ``owned`` databases if the sync fails."""
    try:
        subprocess.run(
            [sys.executable, "-m", "agentflow_core.scripts.sync_system_catalog"],
            cwd=_REPO_ROOT,
            env={**os.environ, **_sync_environment(session)},
            check=True,
        )
    except BaseException:
        asyncio.run(_drop_provisioned(session, *owned))
        raise


def _prepare_session_main(template: str, session: str) -> None:
    """Build a mutation-gate suite's session database: a copy of ``template`` with the system catalog synced.

    The gate forks this process after third-party imports, so the sync runs here rather than in a fresh interpreter
    that would import them again. The gate drops ``session`` itself however this ends.
    """
    global _migrated_template
    _migrated_template = template
    asyncio.run(clone_migrated_tenant(session))
    os.environ.update(_sync_environment(session))
    try:
        runpy.run_path(str(_REPO_ROOT / "scripts" / "sync_system_catalog.py"), run_name="__main__")
    except SystemExit as exit_:
        if exit_.code:
            raise RuntimeError(f"The system catalog sync of {session} failed (exit {exit_.code})") from None


def drop_session_database() -> None:
    """Drop the session database and the migrated template, whichever this process created."""
    _drop_shared_databases()
    if _pending_provision is not None:
        # Collection failed before the first test; the child still owns the databases until it exits.
        try:
            await_session_database()
        except RuntimeError:
            return
    for database in (*(base.name for base in _rollback_bases), SESSION_TENANT, _migrated_template):
        if database in _provisioned_databases:
            asyncio.run(_drop_database(database))


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["--shared-template", template, ready]:
            _build_shared_main(template, Path(ready), lambda: asyncio.run(_create_migrated_database(template)))
        case ["--shared", template, source, ready]:
            _build_shared_main(template, Path(ready), lambda: _build_shared_databases(template, source))
        case ["--from-shared", template, session]:
            _clone_from_shared_main(template, session)
        case ["--prepare", template, session]:
            _prepare_session_main(template, session)
        case [template, session]:
            _provision_main(template, session)
        case arguments:
            raise SystemExit(f"Unexpected arguments: {arguments}")
