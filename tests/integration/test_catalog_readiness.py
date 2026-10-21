"""Interactive reads never converge; owners publish only complete selected catalogs."""

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from framework.agents.database_registry import DatabaseBackedRegistry
from framework.bootstrap import catalog_readiness, tenant_bootstrap
from framework.bootstrap.catalog_readiness import (
    CatalogConvergenceLeaseLost,
    TenantCatalogNotReady,
    require_catalog_ready,
)
from framework.bootstrap.tenant_bootstrap import BootstrapResult, TenantBootstrapError, bootstrap_tenant
from framework.database.base import asyncpg_pgbouncer_connect_args, with_pgbouncer_dialect_args
from framework.database.connection import get_database
from framework.database.migration_models import Agent

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_selected_readiness_blocks_partial_work_and_old_convergers(processing_tenant, monkeypatch):
    db = await get_database()
    revision_a, revision_b = "a" * 64, "b" * 64
    monkeypatch.setattr(catalog_readiness, "catalog_revision", lambda: revision_a)
    agent_id = str(uuid4())
    async with db.async_session_factory() as session:
        session.add(Agent(id=agent_id, name="MainAgent", is_system_agent=True))
        await session.commit()
    calls = []

    async def fail_contents(_db):
        calls.append(1)
        raise TenantBootstrapError(BootstrapResult(errors=["Injected partial convergence"]))

    monkeypatch.setattr(tenant_bootstrap, "_bootstrap_tenant_contents", fail_contents)
    with pytest.raises(TenantBootstrapError, match="partial convergence"):
        await bootstrap_tenant(db, select_revision=True)
    with pytest.raises(TenantCatalogNotReady):
        await require_catalog_ready(db)
    with pytest.raises(TenantCatalogNotReady):
        await DatabaseBackedRegistry().get_agent_by_id(agent_id)

    async def completed(_db):
        calls.append(1)
        return BootstrapResult()

    monkeypatch.setattr(tenant_bootstrap, "_bootstrap_tenant_contents", completed)
    await bootstrap_tenant(db, select_revision=True)
    await require_catalog_ready(db)
    statements = []

    def query(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    event.listen(db.engine.sync_engine, "before_cursor_execute", query)
    try:
        registry = DatabaseBackedRegistry()
        for expected_reads in (2, 1):
            statements.clear()
            await registry._ensure_tenant_initialized()
            assert len(statements) == expected_reads
            assert all(statement.lstrip().upper().startswith("SELECT") for statement in statements)
        assert len(calls) == 2
        monkeypatch.setattr(catalog_readiness, "catalog_revision", lambda: revision_b)
        with pytest.raises(TenantCatalogNotReady):
            await registry._ensure_tenant_initialized()
        with pytest.raises(TenantCatalogNotReady):
            await bootstrap_tenant(db)
        assert len(calls) == 2
        await bootstrap_tenant(db, select_revision=True, compatible_revisions=(revision_a,))
        await require_catalog_ready(db)
        monkeypatch.setattr(catalog_readiness, "catalog_revision", lambda: revision_a)
        await require_catalog_ready(db)
        await bootstrap_tenant(db)  # Compatible old process cannot overwrite the selected catalog.
        assert len(calls) == 3
        async with db.async_session_factory() as session:
            assert await session.scalar(text("SELECT desired_revision FROM system_catalog_state")) == revision_b
        assert db.engine.sync_engine.pool.checkedout() == 0
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", query)
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :id"), {"id": agent_id})
            await session.execute(text("DELETE FROM system_catalog_state"))
            await session.commit()


async def test_default_sync_keeps_the_previous_revision_serving_and_strict_fences_it(processing_tenant, monkeypatch):
    """A rolling deploy syncs with no arguments while the previous image still serves."""
    db = await get_database()
    old, new, unrelated, next_release = "a" * 64, "b" * 64, "c" * 64, "e" * 64
    agent_id = str(uuid4())
    async with db.async_session_factory() as session:
        session.add(Agent(id=agent_id, name="MainAgent", is_system_agent=True))
        await session.commit()
    converged = []

    async def contents(_db):
        converged.append(catalog_readiness.catalog_revision())
        return BootstrapResult()

    monkeypatch.setattr(tenant_bootstrap, "_bootstrap_tenant_contents", contents)

    def running(revision):
        monkeypatch.setattr(catalog_readiness, "catalog_revision", lambda: revision)

    async def compatible():
        async with db.async_session_factory() as session:
            return await session.scalar(text("SELECT compatible_revisions FROM system_catalog_state"))

    async def serves():
        await require_catalog_ready(db)
        assert (await DatabaseBackedRegistry().get_agent_by_id(agent_id)) is not None
        assert not (await bootstrap_tenant(db)).deferred  # a replica of this revision can (re)start

    async def refused():
        with pytest.raises(TenantCatalogNotReady):
            await require_catalog_ready(db)
        with pytest.raises(TenantCatalogNotReady):
            await DatabaseBackedRegistry().get_agent_by_id(agent_id)
        with pytest.raises(TenantCatalogNotReady):
            await bootstrap_tenant(db)

    try:
        running(old)
        await bootstrap_tenant(db, select_revision=True)
        await serves()
        running(new)
        await bootstrap_tenant(db, select_revision=True)  # what scripts/db_migrate.py runs
        assert await compatible() == [old]
        await serves()
        await bootstrap_tenant(db, select_revision=True)  # a rerun does not fence the old replicas either
        assert await compatible() == [old]
        running(old)
        await serves()
        assert converged == [old, new, new]  # the old replica served and restarted without converging
        running(unrelated)
        await refused()
        # A rollout that never replaced the old replicas is followed by the
        # next release: the replicas that are actually serving keep serving.
        running(next_release)
        await bootstrap_tenant(db, select_revision=True)
        assert await compatible() == [new, old]
        running(new)
        await serves()
        running(old)
        await serves()
        running(unrelated)
        await refused()
        # Rolling back selects the old image again: the newer ones keep serving.
        running(old)
        await bootstrap_tenant(db, select_revision=True)
        assert await compatible() == [next_release, new]
        running(next_release)
        await bootstrap_tenant(db, select_revision=True)
        assert await compatible() == [old, new]
        # The implied list is bounded: the oldest revision drops out.
        releases = [f"{number:064x}" for number in range(1, 9)]
        for release in releases:
            running(release)
            await bootstrap_tenant(db, select_revision=True)
        kept = await compatible()
        assert kept == [*reversed(releases[:-1]), next_release]
        assert len(kept) == catalog_readiness._DEFAULT_COMPATIBLE_REVISIONS
        running(old)
        await refused()
        running(next_release)
        await serves()
        # Strict selection keeps the fence: every other revision answers 503.
        running(unrelated)
        await bootstrap_tenant(db, select_revision=True, compatible_revisions=())
        assert await compatible() == []
        await serves()
        running(next_release)
        await refused()
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :id"), {"id": agent_id})
            await session.execute(text("DELETE FROM system_catalog_state"))
            await session.commit()


async def test_competing_and_cancelled_convergers_leave_no_lock_or_idle_transaction(processing_tenant, monkeypatch):
    db = await get_database()
    monkeypatch.setattr(catalog_readiness, "catalog_revision", lambda: "c" * 64)
    started, release = asyncio.Event(), asyncio.Event()

    async def blocked(_db):
        started.set()
        await release.wait()
        return BootstrapResult()

    monkeypatch.setattr(tenant_bootstrap, "_bootstrap_tenant_contents", blocked)
    owner = asyncio.create_task(bootstrap_tenant(db, select_revision=True))
    try:
        await started.wait()
        statements = []

        def query(_conn, _cursor, statement, _params, _context, _many):
            statements.append(statement)

        event.listen(db.engine.sync_engine, "before_cursor_execute", query)
        try:
            assert (await bootstrap_tenant(db)).deferred
        finally:
            event.remove(db.engine.sync_engine, "before_cursor_execute", query)
        # A deferred bootstrap reads the lease, then still runs the level-triggered
        # budget policy check (ordered advisory locks + one batched read, no writes).
        assert len(statements) == 3
        assert all(sql.lstrip().upper().startswith("SELECT") for sql in statements)
        assert "budget_policy_active" in statements[-1]
        async with db.async_session_factory() as session:
            assert (
                await session.scalar(
                    text(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                        "AND state = 'idle in transaction'"
                    )
                )
                == 0
            )
        with pytest.raises(TenantCatalogNotReady):
            await require_catalog_ready(db)
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner
        assert db.engine.sync_engine.pool.checkedout() == 0
        release.set()
        assert not (await bootstrap_tenant(db)).deferred
        await require_catalog_ready(db)
    finally:
        if not owner.done():
            owner.cancel()
            await asyncio.gather(owner, return_exceptions=True)
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM system_catalog_state"))
            await session.commit()


@pytest_asyncio.fixture(params=[False, True], ids=["direct", "pgbouncer-mode"])
async def two_processes(request, processing_tenant, monkeypatch):
    """Two replicas with their own pools, built as with and without DB_PGBOUNCER_MODE.

    Ownership must not depend on the mode: it may keep no state on a session.
    """
    monkeypatch.setattr(catalog_readiness, "catalog_revision", lambda: "d" * 64)
    url = (await get_database()).engine.url.render_as_string(hide_password=False)
    engines = [
        create_async_engine(
            with_pgbouncer_dialect_args(url, request.param),
            connect_args=asyncpg_pgbouncer_connect_args(request.param),
        )
        for _ in range(2)
    ]
    try:
        yield tuple(
            SimpleNamespace(
                engine=engine,
                async_session_factory=sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False),
            )
            for engine in engines
        )
    finally:
        async with engines[0].begin() as connection:
            await connection.execute(text("DELETE FROM system_catalog_state"))
        for engine in engines:
            await engine.dispose()


def _block_convergence_of(monkeypatch, blocked_db=None):
    """Keep one replica (or, unnamed, whichever converges) inside its convergence."""
    runs, started, release = [], asyncio.Event(), asyncio.Event()

    async def contents(db):
        runs.append(db)
        if blocked_db in (None, db):
            started.set()
            await release.wait()
        return BootstrapResult()

    monkeypatch.setattr(tenant_bootstrap, "_bootstrap_tenant_contents", contents)
    return runs, started, release


async def _lease(db):
    async with db.async_session_factory() as session:
        return (
            await session.execute(text("SELECT lease_owner, lease_expires_at FROM system_catalog_state WHERE id = 1"))
        ).one()


async def test_concurrent_convergers_run_once_and_keep_no_session_state(two_processes, monkeypatch):
    runs, started, release = _block_convergence_of(monkeypatch)
    owners = {asyncio.create_task(bootstrap_tenant(db, select_revision=True)): db for db in two_processes}
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        done, pending = await asyncio.wait(owners, timeout=10, return_when=asyncio.FIRST_COMPLETED)
        assert len(done) == len(pending) == 1
        loser, winner = done.pop(), pending.pop()
        assert loser.result().deferred
        assert runs == [owners[winner]]
        # Nothing of the ownership lives on a connection: under transaction
        # pooling a session lock or an open control connection would not hold.
        assert [db.engine.sync_engine.pool.checkedout() for db in two_processes] == [0, 0]
        async with owners[loser].async_session_factory() as session:
            assert await session.scalar(text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'")) == 0
        with pytest.raises(TenantCatalogNotReady):
            await require_catalog_ready(owners[loser])
        release.set()
        assert not (await winner).deferred
        # The replica that backed off now finds the completed catalog.
        assert not (await bootstrap_tenant(owners[loser])).deferred
        assert len(runs) == 1
        for db in two_processes:
            await require_catalog_ready(db)
        assert tuple(await _lease(owners[loser])) == (None, None)
    finally:
        release.set()
        await asyncio.gather(*owners, return_exceptions=True)


async def test_crashed_convergence_owner_is_replaced_only_after_its_lease_expires(two_processes, monkeypatch):
    crashed, successor = two_processes
    monkeypatch.setattr(catalog_readiness, "_LEASE_SECONDS", 1.0)
    monkeypatch.setattr(catalog_readiness, "_LEASE_RENEW_SECONDS", 3600.0)  # a dead owner never renews
    runs, started, release = _block_convergence_of(monkeypatch, crashed)
    owner = asyncio.create_task(bootstrap_tenant(crashed, select_revision=True))
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        assert (await bootstrap_tenant(successor, select_revision=True)).deferred
        assert runs == [crashed]
        await asyncio.sleep(1.2)
        assert not (await bootstrap_tenant(successor, select_revision=True)).deferred
        assert runs == [crashed, successor]
        await require_catalog_ready(successor)
        # The replaced owner wakes up late: it can neither publish nor unpublish.
        release.set()
        with pytest.raises(RuntimeError, match="convergence owner changed"):
            await owner
        await require_catalog_ready(crashed)
        assert tuple(await _lease(successor)) == (None, None)
    finally:
        release.set()
        await asyncio.gather(owner, return_exceptions=True)


async def test_running_owner_renews_its_lease_and_stops_when_it_loses_it(two_processes, monkeypatch):
    holder, contender = two_processes
    monkeypatch.setattr(catalog_readiness, "_LEASE_SECONDS", 1.0)
    monkeypatch.setattr(catalog_readiness, "_LEASE_RENEW_SECONDS", 0.2)
    runs, started, release = _block_convergence_of(monkeypatch, holder)
    owner = asyncio.create_task(bootstrap_tenant(holder, select_revision=True))
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        await asyncio.sleep(1.5)  # longer than one lease: only renewal keeps it
        assert (await bootstrap_tenant(contender, select_revision=True)).deferred
        assert runs == [holder]
        async with contender.async_session_factory() as session:
            await session.execute(text("UPDATE system_catalog_state SET lease_owner = 'another-owner'"))
            await session.commit()
        # Still inside its convergence, the former owner is stopped.
        with pytest.raises(CatalogConvergenceLeaseLost):
            await asyncio.wait_for(owner, timeout=5)
        assert (await _lease(contender)).lease_owner == "another-owner"
        with pytest.raises(TenantCatalogNotReady):
            await require_catalog_ready(holder)
    finally:
        release.set()
        await asyncio.gather(owner, return_exceptions=True)


class _ControlFailures(list):
    claimed_at = None


def _fail_control_statement(monkeypatch, marker):
    """Reject one control statement the way the server refuses a new connection.

    SQLAlchemy does not wrap an error raised while it opens a connection, so the
    caller sees the driver's own exception class.
    """
    import asyncpg

    control, failed = catalog_readiness._control, _ControlFailures()

    async def refusing(db, statement, params=None):
        if statement.startswith("INSERT INTO system_catalog_state"):
            failed.claimed_at = asyncio.get_running_loop().time()
        if marker in statement:
            failed.append(statement)
            raise asyncpg.exceptions.TooManyConnectionsError("sorry, too many clients already")
        return await control(db, statement, params)

    monkeypatch.setattr(catalog_readiness, "_control", refusing)
    return failed


async def test_owner_stops_when_renewal_fails_with_an_unwrapped_driver_error(two_processes, monkeypatch):
    holder, contender = two_processes
    monkeypatch.setattr(catalog_readiness, "_LEASE_SECONDS", 3.0)
    monkeypatch.setattr(catalog_readiness, "_LEASE_RENEW_SECONDS", 1.0)
    runs, started, release = _block_convergence_of(monkeypatch, holder)
    failed = _fail_control_statement(monkeypatch, "SET lease_expires_at")
    owner = asyncio.create_task(bootstrap_tenant(holder, select_revision=True))
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        with pytest.raises(CatalogConvergenceLeaseLost):
            await asyncio.wait_for(owner, timeout=10)
        # The owner was stopped inside its convergence before its lease
        # expired, that is, before another owner could start.
        assert asyncio.get_running_loop().time() - failed.claimed_at < 3.0
        assert len(failed) > 1  # it retried while the lease was still its own
        assert not (await bootstrap_tenant(contender, select_revision=True)).deferred
        assert runs == [holder, contender]
    finally:
        release.set()
        await asyncio.gather(owner, return_exceptions=True)


async def test_failed_lease_release_does_not_fail_a_completed_convergence(two_processes, monkeypatch):
    owner, _ = two_processes
    monkeypatch.setattr(catalog_readiness, "_LEASE_SECONDS", 1.0)

    async def contents(_db):
        return BootstrapResult()

    monkeypatch.setattr(tenant_bootstrap, "_bootstrap_tenant_contents", contents)
    failed = _fail_control_statement(monkeypatch, "SET lease_owner = NULL")
    result = await bootstrap_tenant(owner, select_revision=True)
    assert not result.deferred and not result.errors
    assert len(failed) == 1
    await require_catalog_ready(owner)


async def test_cancellation_while_the_claim_commits_does_not_leave_the_lease(two_processes, monkeypatch):
    cancelled, successor = two_processes
    runs, _started, release = _block_convergence_of(monkeypatch)
    release.set()
    control, claimed = catalog_readiness._control, asyncio.Event()

    async def slow_reply(db, statement, params=None):
        outcome = await control(db, statement, params)
        if statement.startswith("INSERT INTO system_catalog_state"):
            # The server has committed the claim; its reply is still on the way.
            claimed.set()
            await asyncio.sleep(0.2)
        return outcome

    monkeypatch.setattr(catalog_readiness, "_control", slow_reply)
    owner = asyncio.create_task(bootstrap_tenant(cancelled, select_revision=True))
    try:
        await asyncio.wait_for(claimed.wait(), timeout=10)
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner
        assert runs == []
        assert tuple(await _lease(successor)) == (None, None)
        # The next owner is not held back for a lease nobody holds.
        monkeypatch.setattr(catalog_readiness, "_control", control)
        assert not (await bootstrap_tenant(successor, select_revision=True)).deferred
        assert runs == [successor]
    finally:
        await asyncio.gather(owner, return_exceptions=True)


class _Rollout:
    """One tenant database, replicas of several revisions, and a sync that can be held open.

    A replica is this process with ``catalog_revision`` answering its revision.
    ``status`` is what such a replica answers right now: the HTTP status of the
    agent list route on the real application, cross-checked against the agent
    load that admits a chat turn (``app.endpoints.shared.get_agent_by_id``,
    whose ``TenantCatalogNotReady`` the chat routes answer as the same 503).
    """

    def __init__(self, db, agent_id, principal, monkeypatch):
        self.db, self.agent_id, self.principal, self.monkeypatch = db, agent_id, principal, monkeypatch
        self.converged: list[str] = []
        self.entered, self.release = asyncio.Event(), asyncio.Event()
        self.hold: set[str] = set()
        self.fail: set[str] = set()

    def running(self, revision: str) -> None:
        self.monkeypatch.setattr(catalog_readiness, "catalog_revision", lambda: revision)

    async def contents(self, _db):
        revision = catalog_readiness.catalog_revision()
        self.converged.append(revision)
        if revision in self.hold:
            self.entered.set()
            await self.release.wait()
        if revision in self.fail:
            raise TenantBootstrapError(BootstrapResult(errors=["Injected crash in the middle of convergence"]))
        return BootstrapResult()

    async def start_sync(self, revision: str, **selection) -> asyncio.Task:
        """Start the maintenance sync of ``revision`` and return once it is inside convergence."""
        self.running(revision)
        self.entered.clear()
        self.release.clear()
        self.hold = {revision}
        task = asyncio.create_task(bootstrap_tenant(self.db, select_revision=True, **selection))
        await asyncio.wait_for(self.entered.wait(), timeout=10)
        return task

    async def finish_sync(self, revision: str, task: asyncio.Task) -> BootstrapResult:
        self.running(revision)  # publication reads the owner's own revision
        self.hold = set()
        self.release.set()
        return await asyncio.wait_for(task, timeout=10)

    async def status(self, revision: str) -> int:
        from httpx import ASGITransport, AsyncClient

        from app.asgi import app
        from app.endpoints import meta, shared
        from app.middleware.auth0_middleware import get_current_principal, get_current_user

        self.running(revision)
        # A fresh registry per probe: no process-local state may answer for the row.
        registry = DatabaseBackedRegistry()
        self.monkeypatch.setattr(meta, "get_agent_registry", lambda: registry)
        self.monkeypatch.setattr(shared, "get_agent_registry", lambda: registry)
        overrides = {get_current_principal: lambda: self.principal, get_current_user: lambda: self.principal}
        previous = {dependency: app.dependency_overrides.get(dependency) for dependency in overrides}
        app.dependency_overrides.update(overrides)
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await client.get("/api/v1/agents")
        finally:
            for dependency, override in previous.items():
                if override is None:
                    app.dependency_overrides.pop(dependency, None)
                else:
                    app.dependency_overrides[dependency] = override
        if response.status_code == 200:
            assert self.agent_id in {agent["id"] for agent in response.json()}
            assert (await shared.get_agent_by_id(self.agent_id)) is not None
        else:
            assert response.status_code == 503, response.text
            assert response.headers["Retry-After"] == "5"
            with pytest.raises(TenantCatalogNotReady):
                await shared.get_agent_by_id(self.agent_id)
        return response.status_code

    async def row(self):
        async with self.db.async_session_factory() as session:
            return (
                (
                    await session.execute(
                        text(
                            "SELECT desired_revision, completed_revision, compatible_revisions, lease_owner "
                            "FROM system_catalog_state WHERE id = 1"
                        )
                    )
                )
                .mappings()
                .one()
            )


@pytest_asyncio.fixture
async def rollout(processing_tenant, monkeypatch):
    from tests.fixtures.principals import authenticated_principal_fixture

    db = await get_database()
    agent_id = str(uuid4())
    async with db.async_session_factory() as session:
        session.add(
            Agent(
                id=agent_id,
                name="MainAgent",
                is_system_agent=True,
                description="Sync window fixture",
                extra_metadata={"label": "Main", "mention_type_keys": []},
            )
        )
        await session.commit()
    principal = authenticated_principal_fixture(user_id=f"auth0|sync-window-{uuid4()}", tenant_name=processing_tenant)
    state = _Rollout(db, agent_id, principal, monkeypatch)
    monkeypatch.setattr(tenant_bootstrap, "_bootstrap_tenant_contents", state.contents)
    tasks: list[asyncio.Task] = []
    state.tasks = tasks
    try:
        yield state
    finally:
        state.release.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :id"), {"id": agent_id})
            await session.execute(text("DELETE FROM system_catalog_state"))
            await session.commit()


_A, _B, _C = "a" * 64, "b" * 64, "c" * 64


async def _completed(rollout: _Rollout, revision: str) -> None:
    rollout.running(revision)
    assert not (await bootstrap_tenant(rollout.db, select_revision=True)).deferred
    assert await rollout.status(revision) == 200


async def test_previous_revision_serves_while_a_default_sync_of_the_next_one_runs(rollout):
    """main serves requests during convergence; a default sync must not turn them into 503s."""
    await _completed(rollout, _A)
    sync = await rollout.start_sync(_B)  # what scripts/db_migrate.py runs, held inside convergence
    rollout.tasks.append(sync)
    state = await rollout.row()
    assert (state["desired_revision"], state["completed_revision"]) == (_B, _A)
    assert state["compatible_revisions"] == [_A] and state["lease_owner"] is not None
    # The replicas that were serving keep serving, and one of them can restart.
    assert await rollout.status(_A) == 200
    rollout.running(_A)
    restarted = await bootstrap_tenant(rollout.db)
    assert not restarted.deferred and rollout.converged == [_A, _B]
    # The selected revision is not ready before its own convergence completes,
    # and a starting replica of it waits for the owner as before.
    assert await rollout.status(_B) == 503
    rollout.running(_B)
    assert (await bootstrap_tenant(rollout.db)).deferred
    # A revision that was never completed nor kept is refused throughout.
    assert await rollout.status(_C) == 503

    assert not (await rollout.finish_sync(_B, sync)).deferred
    state = await rollout.row()
    assert (state["desired_revision"], state["completed_revision"]) == (_B, _B)
    assert state["compatible_revisions"] == [_A] and state["lease_owner"] is None
    assert await rollout.status(_B) == 200
    assert await rollout.status(_A) == 200
    assert await rollout.status(_C) == 503
    rollout.running(_C)
    with pytest.raises(TenantCatalogNotReady):
        await bootstrap_tenant(rollout.db)

    # Every later deploy reruns the sync for the already completed revision:
    # nothing stops serving for it either.
    rerun = await rollout.start_sync(_B)
    rollout.tasks.append(rerun)
    assert await rollout.status(_B) == 200
    assert await rollout.status(_A) == 200
    assert await rollout.status(_C) == 503
    await rollout.finish_sync(_B, rerun)
    assert (await rollout.row())["compatible_revisions"] == [_A]
    assert rollout.db.engine.sync_engine.pool.checkedout() == 0


async def test_failed_default_sync_leaves_the_previous_revision_serving_and_is_retryable(rollout):
    await _completed(rollout, _A)
    rollout.fail = {_B}
    sync = await rollout.start_sync(_B)
    rollout.tasks.append(sync)
    assert await rollout.status(_A) == 200
    with pytest.raises(TenantBootstrapError, match="Injected crash"):
        await rollout.finish_sync(_B, sync)
    state = await rollout.row()
    # The failed owner released its lease and published nothing.
    assert (state["desired_revision"], state["completed_revision"], state["lease_owner"]) == (_B, _A, None)
    assert await rollout.status(_A) == 200
    rollout.running(_A)
    assert not (await bootstrap_tenant(rollout.db)).deferred  # and can still restart
    assert await rollout.status(_B) == 503
    assert await rollout.status(_C) == 503

    rollout.fail = set()
    rollout.running(_B)
    assert not (await bootstrap_tenant(rollout.db, select_revision=True)).deferred  # the retry
    state = await rollout.row()
    assert (state["desired_revision"], state["completed_revision"]) == (_B, _B)
    assert state["compatible_revisions"] == [_A]
    assert await rollout.status(_B) == 200
    assert await rollout.status(_A) == 200
    assert await rollout.status(_C) == 503
    assert rollout.converged == [_A, _B, _B]


async def test_killed_default_sync_leaves_the_previous_revision_serving_until_a_retry_completes(rollout, monkeypatch):
    await _completed(rollout, _A)
    monkeypatch.setattr(catalog_readiness, "_LEASE_SECONDS", 1.0)
    monkeypatch.setattr(catalog_readiness, "_LEASE_RENEW_SECONDS", 3600.0)  # a dead owner never renews
    killed = await rollout.start_sync(_B)
    rollout.tasks.append(killed)
    assert await rollout.status(_A) == 200
    rollout.running(_B)
    assert (await bootstrap_tenant(rollout.db, select_revision=True)).deferred  # the lease still fences a second owner
    await asyncio.sleep(1.2)
    # Nobody holds the lease any more and nothing was published: no stuck 503.
    assert await rollout.status(_A) == 200
    assert await rollout.status(_B) == 503
    rollout.hold = set()
    rollout.running(_B)
    assert not (await bootstrap_tenant(rollout.db, select_revision=True)).deferred  # the retry takes over
    assert await rollout.status(_B) == 200
    assert await rollout.status(_A) == 200
    # The replaced owner wakes up late: it can neither publish nor unpublish.
    with pytest.raises(RuntimeError, match="convergence owner changed"):
        await rollout.finish_sync(_B, killed)
    state = await rollout.row()
    assert (state["completed_revision"], state["compatible_revisions"], state["lease_owner"]) == (_B, [_A], None)
    assert await rollout.status(_A) == 200
    assert await rollout.status(_C) == 503


@pytest.mark.parametrize("selection", [(), (_C,)], ids=["strict", "explicit-list"])
async def test_strict_or_explicit_sync_withdraws_the_previous_revision_from_selection_on(rollout, selection):
    await _completed(rollout, _A)
    sync = await rollout.start_sync(_B, compatible_revisions=selection)
    rollout.tasks.append(sync)
    state = await rollout.row()
    assert (state["desired_revision"], state["completed_revision"]) == (_B, None)
    assert state["compatible_revisions"] == list(selection)
    for revision in (_A, _B, _C):
        assert await rollout.status(revision) == 503
    rollout.running(_A)
    assert (await bootstrap_tenant(rollout.db)).deferred
    await rollout.finish_sync(_B, sync)
    assert await rollout.status(_B) == 200
    assert await rollout.status(_A) == 503
    assert await rollout.status(_C) == (200 if selection else 503)
    rollout.running(_A)
    with pytest.raises(TenantCatalogNotReady):
        await bootstrap_tenant(rollout.db)


async def test_concurrent_default_syncs_over_a_serving_revision_have_one_converger(rollout):
    await _completed(rollout, _A)
    rollout.running(_B)
    rollout.hold = {_B}
    owners = [asyncio.create_task(bootstrap_tenant(rollout.db, select_revision=True)) for _ in range(2)]
    rollout.tasks.extend(owners)
    await asyncio.wait_for(rollout.entered.wait(), timeout=10)
    done, pending = await asyncio.wait(owners, timeout=10, return_when=asyncio.FIRST_COMPLETED)
    assert len(done) == len(pending) == 1
    assert done.pop().result().deferred
    assert rollout.converged == [_A, _B]
    assert await rollout.status(_A) == 200
    assert await rollout.status(_B) == 503
    assert not (await rollout.finish_sync(_B, pending.pop())).deferred
    assert rollout.converged == [_A, _B]
    state = await rollout.row()
    assert (state["completed_revision"], state["compatible_revisions"], state["lease_owner"]) == (_B, [_A], None)
    assert await rollout.status(_B) == 200
    assert await rollout.status(_A) == 200


async def test_rollback_keeps_the_replicas_of_the_reselected_revision_serving(rollout):
    """An interrupted rollout is rolled back by syncing the image that is still serving."""
    await _completed(rollout, _A)
    await _completed(rollout, _B)  # B's replicas never replaced A's: A serves as a kept revision
    assert await rollout.status(_A) == 200
    back = await rollout.start_sync(_A)
    rollout.tasks.append(back)
    assert await rollout.status(_A) == 200  # the only replicas that serve do not stop for their own sync
    assert await rollout.status(_B) == 200
    assert await rollout.status(_C) == 503
    await rollout.finish_sync(_A, back)
    state = await rollout.row()
    assert (state["desired_revision"], state["completed_revision"]) == (_A, _A)
    assert state["compatible_revisions"] == [_B]
    assert await rollout.status(_A) == 200
    assert await rollout.status(_B) == 200


@pytest.mark.parametrize("after_failed_sync_of", [None, _B], ids=["rerun", "rollback"])
async def test_failed_sync_of_the_completed_revision_fails_its_caller_and_the_rerun_converges_again(
    rollout, after_failed_sync_of
):
    """The row cannot show this failure: the caller's outcome (the CLI exit status) is the result."""
    await _completed(rollout, _A)
    if after_failed_sync_of:
        # A newer revision's sync failed part-way; the completed image is synced again to restore the catalog.
        rollout.fail = {after_failed_sync_of}
        failed = await rollout.start_sync(after_failed_sync_of)
        rollout.tasks.append(failed)
        with pytest.raises(TenantBootstrapError, match="Injected crash"):
            await rollout.finish_sync(after_failed_sync_of, failed)
    rollout.fail = {_A}
    sync = await rollout.start_sync(_A)
    rollout.tasks.append(sync)
    assert await rollout.status(_A) == 200  # nothing stops serving for a sync of the completed revision
    # The failure reaches the caller, so scripts/sync_system_catalog.py exits nonzero.
    with pytest.raises(TenantBootstrapError, match="Injected crash"):
        await rollout.finish_sync(_A, sync)
    state = await rollout.row()
    # Documented limit (docs/operations/catalog-readiness.md, "Sync window"): completion was never
    # withdrawn, so the row reads complete and a starting replica has nothing to converge.
    assert (state["desired_revision"], state["completed_revision"], state["lease_owner"]) == (_A, _A, None)
    assert await rollout.status(_A) == 200
    converged = len(rollout.converged)
    rollout.running(_A)
    assert not (await bootstrap_tenant(rollout.db)).deferred
    assert len(rollout.converged) == converged

    # The rerun the runbook asks for must converge again, whatever the row says, and publish.
    rollout.fail = set()
    rollout.running(_A)
    assert not (await bootstrap_tenant(rollout.db, select_revision=True)).deferred
    assert rollout.converged[converged:] == [_A]
    state = await rollout.row()
    assert (state["desired_revision"], state["completed_revision"], state["lease_owner"]) == (_A, _A, None)
    assert await rollout.status(_A) == 200
    assert await rollout.status(_C) == 503


async def test_full_catalog_owner_publishes_and_completed_startup_is_read_only(requires_database):
    from framework.database.connection import _tenant_database_registry, tenant_context
    from framework.database.tenant_provisioning import TenantProvisioner

    tenant = f"catalog-test-{uuid4().hex[:12]}"
    provisioner = TenantProvisioner()
    created = await provisioner.create_database(tenant)
    assert created, "Disposable catalog tenant must be newly created"
    try:
        await provisioner.run_migrations(tenant)
        async with tenant_context(tenant):
            db = await get_database()
            from scripts.sync_system_catalog import register_runtime_catalog_modules

            register_runtime_catalog_modules()
            catalog_readiness.catalog_revision.cache_clear()
            result = await bootstrap_tenant(db, select_revision=True)
            assert not result.errors and not result.deferred
            await require_catalog_ready(db)
            assert any(agent.name == "MainAgent" for agent in await db.list_agents(limit=None))
            statements = []

            def query(_conn, _cursor, statement, _params, _context, _many):
                statements.append(statement)

            event.listen(db.engine.sync_engine, "before_cursor_execute", query)
            try:
                assert (await bootstrap_tenant(db)).agents_upserted == 0
                # one durable readiness read, no lease; then the level-triggered budget
                # policy check (ordered advisory locks + one batched read, no writes).
                assert len(statements) == 3
                assert all(sql.lstrip().upper().startswith("SELECT") for sql in statements)
                assert db.engine.sync_engine.pool.checkedout() == 0
            finally:
                event.remove(db.engine.sync_engine, "before_cursor_execute", query)
    finally:
        entry = _tenant_database_registry.detach_for_testing(tenant)
        if entry is not None:
            await entry.close()
        await provisioner.deprovision_tenant(tenant, force=True, deprovision_s3_bucket=False)
