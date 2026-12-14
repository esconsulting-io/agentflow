"""Fixtures for multi-tenant security tests.

Provisions two disposable tenant databases via ``TenantProvisioner`` so the
isolation tests can authenticate as tenant A, create a resource, re-auth
as tenant B, and verify the REST API refuses to serve it. Both tenants
are dropped at session teardown regardless of test outcome.

Skipped when ``DATABASE_URL`` isn't configured — these tests are
meaningless without a real Postgres. Local runs must supply the connection
environment explicitly; CI supplies its own ephemeral service database.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
import contextlib
from contextvars import ContextVar
import os
from urllib.parse import urlparse
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio

from tests.fixtures.principals import authenticated_principal_fixture
from tests.fixtures.session_database import clone_migrated_tenant


def _sync_postgres_env_from_database_url() -> None:
    """Populate ``POSTGRES_*`` env vars from ``DATABASE_URL`` when missing.

    ``TenantProvisioner`` reads ``POSTGRES_USER`` / ``POSTGRES_PASSWORD`` /
    ``POSTGRES_HOST`` / ``POSTGRES_PORT`` directly from env. In CI (and common
    explicit local invocations) only ``DATABASE_URL`` is set; the provisioner then falls back
    to the built-in defaults (``postgres`` / empty password) and auth fails
    against the ``agentflow`` service user. This helper derives the missing
    env vars from ``DATABASE_URL`` once, at test-module import time, so the
    fixture doesn't need to teach every call site about connection strings.
    """
    url = os.getenv("DATABASE_URL")
    if not url:
        return
    parsed = urlparse(url.replace("postgresql+asyncpg://", "postgresql://"))
    if parsed.username and "POSTGRES_USER" not in os.environ:
        os.environ["POSTGRES_USER"] = parsed.username
    if parsed.password and "POSTGRES_PASSWORD" not in os.environ:
        os.environ["POSTGRES_PASSWORD"] = parsed.password
    if parsed.hostname and "POSTGRES_HOST" not in os.environ:
        os.environ["POSTGRES_HOST"] = parsed.hostname
    if parsed.port and "POSTGRES_PORT" not in os.environ:
        os.environ["POSTGRES_PORT"] = str(parsed.port)


_sync_postgres_env_from_database_url()


# A stable random prefix per test run keeps the two provisioned tenants
# distinct from the dev tenant and from any parallel CI shard. The UUID
# suffix is short because Postgres database names have a 63-char cap.
def _unique_tenant_name(role: str) -> str:
    return f"isolation-{role}-{uuid.uuid4().hex[:8]}"


async def _drop_tenant_engine_cache(tenants: list[str]) -> None:
    """Evict the SQLAlchemy engine cache for the given tenants.

    ``framework.database.connection`` caches one engine per tenant so HTTP
    workers don't pay setup on every request. Engines are asyncio-loop-bound;
    when they cross a loop boundary (session fixture → function test) they
    raise ``Future attached to a different loop``. Clearing the entry lets
    the next ``get_database(tenant)`` call rebuild on the current loop.
    """
    from framework.database.connection import _tenant_database_registry

    for name in tenants:
        entry = _tenant_database_registry.detach_for_testing(name)
        if entry is not None:
            # ``PostgreSQLSessionPool.close()`` disposes the engine + clears
            # the session factory; that's exactly what we need here.
            with contextlib.suppress(Exception):
                await entry.close()


async def _evict_null_pool_engines() -> None:
    """Evict every cached tenant database whose engine was built with ``NullPool``.

    Tests outside ``tests/security/`` share the worker's tenant cache and assume
    the production queue pool (for example, they count checked-out connections).
    """
    from sqlalchemy.pool import NullPool

    from framework.database.connection import _tenant_database_registry

    for name, database in list(_tenant_database_registry.instances.items()):
        engine = getattr(database, "engine", None)
        if engine is None or not isinstance(engine.sync_engine.pool, NullPool):
            continue
        detached = _tenant_database_registry.detach_for_testing(name)
        if detached is not None:
            # The engine may belong to an earlier test's event loop; disposal is best effort, eviction is not.
            with contextlib.suppress(Exception):
                await detached.close()


async def _drop_tenant_database(tenant: str) -> None:
    """Drop a tenant database using ``TenantProvisioner.deprovision_tenant``.

    ``force=True`` evicts lingering pool connections before the drop so
    the teardown isn't blocked by pooled sessions that haven't returned.
    Best-effort: any exception is swallowed so teardown continues for
    sibling tenants.
    """
    from framework.database.tenant_provisioning import TenantProvisioner

    with contextlib.suppress(Exception):
        await TenantProvisioner().deprovision_tenant(tenant, force=True, deprovision_s3_bucket=False)


@pytest_asyncio.fixture(autouse=True, scope="package", loop_scope="session")
async def _force_null_pool_for_security_tests() -> AsyncIterator[None]:
    """Force every SQLAlchemy engine created while ``tests/security/`` runs to use ``NullPool``.

    The security tests do two things back-to-back that break the default
    queue-pool asyncpg setup:

    1. A session-scoped ``isolated_tenants`` fixture provisions two Postgres
       databases on the session event loop.
    2. Each function-scoped test then seeds via ``get_database()`` AND fires
       an HTTP request through starlette's ``BaseHTTPMiddleware``. The
       middleware runs the downstream ASGI app inside a *child* anyio task
       spawned with its own task group, which ends up with a loop context
       distinct from the one that created the cached asyncpg connection.

    When sqlalchemy's ``AsyncAdaptedQueuePool`` pre-pings the cached
    connection on checkout, asyncpg raises:

        RuntimeError: Task ... got Future ... attached to a different loop

    and the endpoint returns 500.

    ``NullPool`` creates a brand-new connection on every checkout and
    disposes it on release — no caching, no cross-loop ping. That's
    strictly slower but the only pool semantics that are safe across the
    fan-out event-loop structure pytest-asyncio + starlette imposes. This
    fixture is scoped to the ``tests/security/`` package; production still
    uses the default queue pool.

    Package scope matters under pytest-xdist: one worker runs security tests
    and other packages in any order. pytest tears this fixture down as soon as
    the worker moves to a test outside the package, and the teardown closes
    cached tenant engine that was built with ``NullPool``, so none reaches a
    later test that counts pool checkouts.
    """
    import sqlalchemy.ext.asyncio as _sa_async
    from sqlalchemy.pool import NullPool

    original_create = _sa_async.create_async_engine

    def _create_async_engine_null_pool(*args, **kwargs):
        kwargs["poolclass"] = NullPool
        # QueuePool-only kwargs must be stripped — NullPool rejects them.
        for key in ("pool_size", "max_overflow", "pool_timeout", "pool_recycle", "pool_pre_ping", "pool_use_lifo"):
            kwargs.pop(key, None)
        return original_create(*args, **kwargs)

    _sa_async.create_async_engine = _create_async_engine_null_pool
    # ``framework.database.postgresql`` imported the symbol at module load
    # time, so monkey-patch the qualified reference there too.
    import framework.database.postgresql as _pg

    original_pg_create = _pg.create_async_engine
    _pg.create_async_engine = _create_async_engine_null_pool
    try:
        yield
    finally:
        _sa_async.create_async_engine = original_create
        _pg.create_async_engine = original_pg_create
        await _evict_null_pool_engines()


@pytest_asyncio.fixture(autouse=True)
async def _drop_engine_cache_between_tests(isolated_tenants: tuple[str, str]) -> AsyncIterator[None]:
    """Drop the tenant engine cache around every test function.

    Works in tandem with ``_force_null_pool_for_security_tests``: NullPool
    guarantees no connection is cached across event loops, but the
    tenant database registry still caches the ``PostgreSQLSessionPool``
    wrapper itself. Dropping that between tests ensures each test rebuilds
    a fresh interface on its own loop — avoids any stale state bleeding
    from test N into test N+1.
    """
    await _drop_tenant_engine_cache(list(isolated_tenants))
    yield
    await _drop_tenant_engine_cache(list(isolated_tenants))


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def isolated_tenants() -> AsyncIterator[tuple[str, str]]:
    """Provision two disposable tenants and yield ``(tenant_a, tenant_b)``.

    Each tenant gets its own Postgres database, a copy of the process's
    migrated template, seeded with the default resource catalog. Both databases are dropped at session teardown.

    A failed provision still triggers the teardown branch so a half-set-up
    tenant doesn't leak state between sessions.
    """
    if not os.getenv("DATABASE_URL"):
        pytest.fail(
            "Prerequisite missing: tenant-isolation tests provision two PostgreSQL tenants, so DATABASE_URL "
            "must locate a server (CI uses pgvector/pgvector:pg16 - see .github/workflows/ci.yml)."
        )

    from framework.database.connection import close_database
    from framework.database.tenant_provisioning import TenantProvisioner

    tenant_a = _unique_tenant_name("a")
    tenant_b = _unique_tenant_name("b")
    provisioner = TenantProvisioner()

    # Track every name we *intended* to provision, not just the ones that
    # completed cleanly. The database exists before model defaults and
    # seeding run — so a seeding failure leaves a real database on disk
    # even though we raise. Teardown must still drop
    # it, otherwise the next run collides on the same UUID prefix (low-
    # probability but possible) and the docstring's "a half-set-up tenant
    # doesn't leak state between sessions" claim silently regresses.
    all_names: list[str] = [tenant_a, tenant_b]
    try:
        for name in all_names:
            await clone_migrated_tenant(name)
            await provisioner.initialize_model_defaults(name)
            await provisioner.seed_default_data(name)

        # Seeding owns both engines and the registry reaper on this session loop.
        # Finish that lifecycle here before function-scoped tests open their own registry.
        await close_database()

        yield tenant_a, tenant_b
    finally:
        # Tear down in reverse order. ``_drop_tenant_database`` uses
        # ``DROP DATABASE IF EXISTS`` so this is safe to call for every
        # name we attempted, even if provisioning never reached that row.
        for name in reversed(all_names):
            await _drop_tenant_database(name)
        await close_database()


# Per-request test identity carried on a ContextVar. An earlier version
# stored identity via ``app.dependency_overrides`` on every factory call;
# that was a process-wide overwrite, so creating client B silently
# re-identified every later request from client A as tenant B. A
# header-based attempt ran into a FastAPI DI quirk where ``Request`` in
# a dependency-override signature gets mis-read as a query parameter
# (returning 422 with ``loc=["query","request"]``). ContextVar avoids
# both: each client wraps its request methods to set the ContextVar,
# overrides read it, and Python's per-task context-copy semantics
# keep clients independent even under asyncio.gather.
_test_identity_var: ContextVar[tuple[str, str] | None] = ContextVar("test_identity", default=None)


@pytest_asyncio.fixture
async def asgi_client_as():
    """Return a factory that builds an ASGI client authenticated as a given tenant.

    Usage::

        client_a = await asgi_client_as(tenant_a, user_id="user-a1")
        client_b = await asgi_client_as(tenant_b, user_id="user-b1")

        # Each client's requests authenticate as its own tenant — header-based,
        # so the clients don't share a global override.
        await client_a.get("/api/v1/conversations")
        await client_b.get("/api/v1/conversations")

    Under the hood, this fixture installs three dependency overrides once
    (for ``get_current_user``, ``get_optional_user``, and
    ``get_current_principal``). All three read the caller's identity from
    request headers — so two clients with different headers can interleave
    without stomping on each other.
    """
    from fastapi import HTTPException

    from app.asgi import app
    from app.endpoints.shared import get_agent_registry as _peek_registry, set_agent_registry
    from app.middleware.auth0_middleware import (
        AuthenticatedPrincipal,
        get_current_principal,
        get_current_user,
        get_optional_user,
    )
    from framework.database.connection import set_current_tenant

    # Endpoints that route through ``get_agent_by_id`` (prompts, management,
    # etc.) rely on a module-level agent registry that ``lifespan`` normally
    # installs during startup. ``ASGITransport(app=app)`` bypasses lifespan,
    # so the registry is missing and those endpoints 500 on first access.
    # Install a database-backed registry for the duration of this fixture,
    # restoring the prior value on teardown so we don't leak into suites
    # that rely on the registry being unset.
    registry_was_set = True
    try:
        _peek_registry()
    except RuntimeError:
        registry_was_set = False

    if not registry_was_set:
        from framework.bootstrap.database_registry import DatabaseBackedRegistry

        set_agent_registry(DatabaseBackedRegistry(cache_enabled=False))

    clients: list[AsyncClient] = []
    previous = {
        dep: app.dependency_overrides.get(dep) for dep in (get_current_user, get_optional_user, get_current_principal)
    }

    def _build_user(tenant_name: str, user_id: str) -> AuthenticatedPrincipal:
        # Mirror production: after JWT validation, the real
        # ``get_current_user`` calls ``set_current_tenant`` so
        # downstream ``get_database()`` resolves the right engine.
        set_current_tenant(tenant_name)
        return authenticated_principal_fixture(
            user_id=f"auth0|{user_id}",
            email=f"{user_id}@{tenant_name}.test",
            tenant_name=tenant_name,
        )

    async def _fake_current_user() -> AuthenticatedPrincipal:
        identity = _test_identity_var.get()
        if identity is None:
            raise HTTPException(status_code=401, detail="Missing test identity contextvar")
        return _build_user(*identity)

    async def _fake_optional_user() -> AuthenticatedPrincipal | None:
        identity = _test_identity_var.get()
        return _build_user(*identity) if identity else None

    app.dependency_overrides[get_current_user] = _fake_current_user
    app.dependency_overrides[get_optional_user] = _fake_optional_user
    # ``get_current_principal`` returns either a user or a machine principal;
    # for isolation tests we only authenticate users, so delegate to the
    # same path as ``get_current_user``.
    app.dependency_overrides[get_current_principal] = _fake_current_user

    class _IdentifiedClient(AsyncClient):
        """An httpx client that pins a tenant/user identity on every request.

        Each outbound request sets the ``_test_identity_var`` ContextVar
        just before ``super().request()`` awaits the ASGI call. Because
        the ASGI transport runs in the caller's coroutine context, the
        ContextVar is visible inside the FastAPI dependency chain. Two
        clients for different tenants can interleave freely without
        stomping on each other — each request sets its own identity.
        """

        def __init__(self, *, tenant: str, user_id: str, **kwargs):
            super().__init__(**kwargs)
            self._identity = (tenant, user_id)

        async def send(self, request, **kwargs):
            token = _test_identity_var.set(self._identity)
            try:
                return await super().send(request, **kwargs)
            finally:
                _test_identity_var.reset(token)

    async def _factory(tenant_name: str, user_id: str = "user-auto") -> AsyncClient:
        client = _IdentifiedClient(
            tenant=tenant_name,
            user_id=user_id,
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        )
        clients.append(client)
        return client

    try:
        yield _factory
    finally:
        for client in clients:
            await client.aclose()
        for dep, prior in previous.items():
            if prior is not None:
                app.dependency_overrides[dep] = prior
            else:
                app.dependency_overrides.pop(dep, None)
        if not registry_was_set:
            set_agent_registry(None)
