"""
Database connection management for AgentFlow.

This module provides a centralized way to get database instances and manage
tenant-scoped PostgreSQL connections. Database is required for all operations.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
import contextlib
from contextvars import Token
from typing import cast

import asyncpg
from sqlalchemy import text
from sqlalchemy.engine.url import URL, make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from config import environment as envvars
from config.database_pool import DB_MAX_OVERFLOW_DEFAULT, DB_POOL_SIZE_DEFAULT, parse_env_int
from config.env_types import env_bool
from config.settings import settings
import framework.database as database
from framework.database.admission_retry import acquire_with_retry
from framework.database.base import DatabaseConfig, db_pgbouncer_mode_enabled
from framework.database.migration_plan import ExtensionMigrationError, build_migration_plan
from framework.database.schema_readiness import (
    database_migrations_current,
    fleet_migrations_current,
    uses_fleet_readiness,
)
from framework.database.tenant_registry import TenantDatabaseRegistry, TenantDatabaseRegistrySettings
from framework.database_endpoint import DatabaseEndpoint, validate_tenant_name
from framework.identity.principal import current_auth_principal
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import exception_log_data
from framework.tenant_scope import CURRENT_TENANT, current_tenant_id
from framework.utils.db_session import require_open_transaction, session_scope
from framework.utils.startup_slot import StartupSlot

logger = get_logger()

#
# Database-per-tenant support
#
# When a tenant name is present in the current request/task context, we create
# (and cache) a tenant-scoped database instance whose DATABASE_URL points at
# that tenant's database.
_registry_settings = TenantDatabaseRegistrySettings.from_env()
MAX_TENANT_DATABASE_INSTANCES = _registry_settings.max_instances
# Errors that mean "the database is unreachable right now" — safe to report as
# unhealthy/not-ready and retry. ``RuntimeError`` is deliberately excluded: it is
# also how ``get_database()`` signals misconfiguration/capacity faults (missing
# ``DATABASE_URL``, tenant-instance cache at capacity, "Tenant is required"),
# which must surface as hard faults rather than be masked as transient
# connectivity loss. Only the "Tenant is required" case is benign and is routed
# to the unscoped fallback via ``_is_missing_tenant_error``.
DATABASE_CONNECTIVITY_ERRORS = (ConnectionError, OSError, SQLAlchemyError)
_MISSING_TENANT_MESSAGE = "Tenant is required"


def set_current_tenant(tenant_name: str | None) -> Token[str | None]:
    """Set the current tenant name for this request/task context."""
    if tenant_name is None:
        return CURRENT_TENANT.set(None)
    tenant_name = validate_tenant_name(tenant_name)
    return CURRENT_TENANT.set(tenant_name)


def get_current_tenant() -> str | None:
    """Get the current tenant name for this request/task context."""
    return CURRENT_TENANT.get()


@contextlib.asynccontextmanager
async def tenant_context(tenant_name: str):
    """Scope a block to a tenant — set the contextvar on enter, restore on exit.

    ``ContextVar.reset()`` guarantees the previous value is restored even if
    the block raises. This makes nested tenant scopes safe: a helper can pin an
    explicit tenant without clearing the caller's outer request scope.

    Safe under ``asyncio.gather``: contextvars are copied per task at task-
    creation time, so sibling tasks each see their own set/reset.
    """
    token = set_current_tenant(tenant_name)
    try:
        yield
    finally:
        CURRENT_TENANT.reset(token)


def get_initialized_tenants() -> list[str]:
    """Return a snapshot of tenant names with initialized database instances in this process."""
    return list(_active_tenant_database_registry().instances.copy())


def _build_tenant_database_url(tenant_name: str) -> str:
    """
    Build a tenant-scoped DATABASE_URL (db name == tenant_name).

    Priority:
    - Use AURORA_* env vars (core API-aligned)
    - Else fall back to rewriting DATABASE_URL
    """
    tenant_name = validate_tenant_name(tenant_name)
    return DatabaseEndpoint.from_env().url_for(tenant_name).render_as_string(hide_password=False)


def _build_healthcheck_database_url() -> str:
    """Build a DSN for readiness checks when no tenant context is bound."""
    database_url = envvars.DATABASE_URL.get()
    if database_url:
        parsed = make_url(database_url)
        if parsed.drivername in ("postgresql", "postgres"):
            parsed = parsed.set(drivername="postgresql+asyncpg")
        return parsed.render_as_string(hide_password=False)

    host = envvars.AURORA_ENDPOINT.get()
    username = envvars.AURORA_USERNAME.get()
    password = envvars.AURORA_PASSWORD.get()
    port = envvars.AURORA_PORT.get("5432")

    if host and username and password is not None:
        database = envvars.DB_HEALTHCHECK_DATABASE.get("postgres").strip() or "postgres"
        url = URL.create(
            drivername="postgresql+asyncpg",
            username=username,
            password=password,
            host=host,
            port=int(port),
            database=database,
        )
        return url.render_as_string(hide_password=False)

    raise RuntimeError("DATABASE_URL environment variable is required but not set.")


def parse_database_url(database_url: str) -> DatabaseConfig:
    """Parse a database URL and return appropriate configuration."""
    parsed = make_url(database_url)

    if parsed.drivername not in ("postgresql", "postgres", "postgresql+asyncpg"):
        raise ValueError(f"Unsupported database scheme: {parsed.drivername}")

    # Convert to asyncpg if using standard postgresql:// scheme
    if parsed.drivername in ("postgresql", "postgres"):
        parsed = parsed.set(drivername="postgresql+asyncpg")

    # Connection math for multi-replica deployment:
    # Total worst-case PG connections = replicas * tenants * (pool_size + max_overflow)
    # plus one readiness slot per process. Base pool slots are HELD while idle;
    # overflow slots open for bursts and close on return, so burst capacity is
    # deliberately carried in DB_MAX_OVERFLOW (default 10) over a small held
    # floor (DB_POOL_SIZE default 1). The managed registry's
    # DB_TENANT_ADMISSION_LIMIT gates concurrent leases per tenant. Its implicit
    # default is min(pool capacity, process limit), normally 11, and it MUST stay
    # <= pool_size + max_overflow — validated when the managed
    # registry is constructed with DB_TENANT_REGISTRY_ENABLED on — so
    # saturation beyond the limit still fails fast with a retryable 503
    # instead of queueing up to DB_POOL_TIMEOUT.
    #
    # Sizing recipe when tuning per environment: set the admission limit from
    # measured foreground/child, trace, and worker demand; no fixed connection
    # count per turn covers tool fan-out. Set pool + overflow >= the admission
    # limit with the growth in overflow, then check supply:
    # replicas * warm tenants * pool_size (held) plus
    # replicas * concurrently-bursting tenants * max_overflow (borrowed)
    # must stay under ~80% of the server's max_connections. Past that,
    # add pgbouncer rather than starving tenants.
    return DatabaseConfig(
        database_type="postgresql",
        connection_string=parsed.render_as_string(hide_password=False),
        pool_size=parse_env_int("DB_POOL_SIZE", DB_POOL_SIZE_DEFAULT, minimum=1),
        max_overflow=parse_env_int("DB_MAX_OVERFLOW", DB_MAX_OVERFLOW_DEFAULT, minimum=0),
        pool_timeout=parse_env_int("DB_POOL_TIMEOUT", 30, minimum=1),
        pool_recycle=parse_env_int("DB_POOL_RECYCLE", 3600, minimum=1),
        pool_pre_ping=env_bool("DB_POOL_PRE_PING", default=True),
        pool_use_lifo=env_bool("DB_POOL_USE_LIFO", default=True),
        echo=env_bool("DB_ECHO", default=False),
        pgbouncer_mode=db_pgbouncer_mode_enabled(),
    )


def create_database_instance(config: DatabaseConfig) -> database.PostgreSQLDatabase:
    """Create the configured PostgreSQL database instance."""
    if config.database_type != "postgresql":
        raise ValueError(f"Unsupported database type: {config.database_type}")
    return database.PostgreSQLDatabase(config)


def _create_tenant_database(tenant_name: str) -> database.PostgreSQLDatabase:
    tenant_url = _build_tenant_database_url(tenant_name)
    return create_database_instance(parse_database_url(tenant_url))


_tenant_database_registry = TenantDatabaseRegistry(
    create_database=_create_tenant_database,
    max_instances=MAX_TENANT_DATABASE_INSTANCES,
    settings=_registry_settings,
)


# A test can serve tenant databases from its own bounded registry instead of the process registry.
_tenant_database_registry_override: StartupSlot[TenantDatabaseRegistry] = StartupSlot(
    missing="No tenant database registry override is installed."
)


def _active_tenant_database_registry() -> TenantDatabaseRegistry:
    override = _tenant_database_registry_override.value
    return _tenant_database_registry if override is None else override


def _reset_tenant_registry_for_testing() -> None:
    _tenant_database_registry.reset_for_testing()


@contextlib.contextmanager
def use_tenant_database_registry_for_testing(registry: TenantDatabaseRegistry) -> Iterator[TenantDatabaseRegistry]:
    """Serve tenant databases from ``registry`` inside the block, then go back to the process registry."""
    with _tenant_database_registry_override.override(registry):
        yield registry


def _parse_healthcheck_database_config() -> DatabaseConfig:
    """Return the unscoped readiness DB config without spending tenant pool capacity."""
    return parse_database_url(_build_healthcheck_database_url()).model_copy(
        update={
            "pool_size": 1,
            "max_overflow": 0,
        }
    )


class ReadinessDatabase:
    """The unscoped readiness database, created on first use and closed by ``close_database``."""

    __slots__ = ("_lock", "instance")

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self.instance: database.PostgreSQLDatabase | None = None

    async def get(self) -> database.PostgreSQLDatabase:
        async with self._lock:
            if self.instance is None:
                instance = create_database_instance(_parse_healthcheck_database_config())
                await instance.initialize()
                self.instance = instance
            return self.instance

    async def close(self) -> None:
        instance, self.instance = self.instance, None
        if instance is None:
            return
        try:
            await instance.close()
        except DATABASE_CONNECTIVITY_ERRORS as e:
            logger.warning(
                "Failed closing readiness database connection",
                event="database.readiness_connection.close_failed",
                data=exception_log_data(e),
            )
        logger.info("Readiness database connection closed")


readiness_database = ReadinessDatabase()


async def _healthcheck_database() -> database.PostgreSQLDatabase:
    """Return the unscoped readiness database instance."""
    return await readiness_database.get()


def require_matching_tenant_identity(tenant_name: str) -> str:
    """Validate an explicit business tenant before DB or warm-cache access.

    Configured standalone calls may select an explicit tenant. Context-only
    mode requires a task binding; all bound execution identities must agree.
    """
    tenant_name = validate_tenant_name(tenant_name)
    task_tenant = get_current_tenant()
    if task_tenant is None and settings.AGENTFLOW_TENANT_ROUTING_MODE == "context":
        raise RuntimeError(f"{_MISSING_TENANT_MESSAGE}. Bind tenant_context before business cache access.")

    principal = current_auth_principal.get()
    principal_tenant = principal.tenant_name if principal is not None else None
    for bound_tenant in (task_tenant, current_tenant_id.get(), principal_tenant):
        if bound_tenant is not None and validate_tenant_name(bound_tenant) != tenant_name:
            raise RuntimeError("Tenant routing context does not match the bound execution identity")
    return tenant_name


def resolved_tenant_name() -> str | None:
    """Resolve the tenant identity exactly as ``get_database`` does.

    Request contexts carry the tenant in the ContextVar; single-tenant and
    operational entrypoints carry it in ``TENANT`` or, in any environment,
    in the database name of ``DATABASE_URL``. Anything that must agree with
    the storage layer about which tenant it is acting on (for example
    tenant-namespaced cache invalidation) resolves through this one chain
    rather than reading the ContextVar directly. In declared context-only mode,
    an unbound task resolves no tenant even when standalone configuration exists.
    """
    tenant_name = get_current_tenant()
    if tenant_name is None:
        if settings.AGENTFLOW_TENANT_ROUTING_MODE == "context":
            return None
        tenant_name = envvars.TENANT.get()
    if not tenant_name:
        # Use the configured database when neither request context nor TENANT is set.
        database_url = envvars.DATABASE_URL.get("")
        if database_url:
            try:
                tenant_name = make_url(database_url).database or None
            except (ArgumentError, ValueError):
                tenant_name = None
    if not tenant_name:
        return None
    return require_matching_tenant_identity(tenant_name)


def require_resolved_tenant_name() -> str:
    """Require the canonical database/cache identity, including configured standalone use."""
    tenant_name = resolved_tenant_name()
    if not tenant_name:
        raise RuntimeError(f"{_MISSING_TENANT_MESSAGE}. Set tenant via Auth0 request context or set TENANT env var.")
    return validate_tenant_name(tenant_name)


def require_current_tenant(message: str, *, error: type[Exception] = RuntimeError) -> str:
    """The request/task tenant, or raise ``error(message)`` when none is bound.

    Unlike ``require_resolved_tenant_name`` it never falls back to the configured standalone tenant: callers that
    must run inside an authenticated tenant scope use this one.
    """
    tenant = get_current_tenant()
    if not tenant:
        raise error(message)
    return tenant


async def get_database() -> database.PostgreSQLDatabase:
    """
    Get a database instance, creating it if necessary.

    If a tenant is set in the current request/task context, returns a tenant-scoped
    database instance (database-per-tenant). Otherwise, returns a single global
    database instance from DATABASE_URL (single-tenant path).

    Raises:
        RuntimeError: If DATABASE_URL is not set or database initialization fails.

    Returns:
        Initialized database instance.
    """
    tenant_name = require_resolved_tenant_name()

    try:
        return cast(
            database.PostgreSQLDatabase,
            await acquire_with_retry(lambda: _active_tenant_database_registry().get_or_create(tenant_name)),
        )
    except Exception as e:
        e.add_note(f"Failed to initialize database for tenant {tenant_name}")
        raise


async def require_canonical_tenant_session(session: AsyncSession) -> None:
    """Require an active transaction on the current tenant's canonical engine."""
    if not session.in_transaction():
        raise RuntimeError("Supplied database session must have an active transaction")
    database = await get_database()
    if session.bind is not database.engine:
        raise RuntimeError("Supplied database session is not bound to the canonical tenant engine")


def _is_missing_tenant_error(exc: BaseException) -> bool:
    """True when ``get_database()`` failed only because no tenant is bound.

    This is not a fault: readiness/health paths fall back to an unscoped
    connection so a tenant-agnostic worker can still verify reachability.
    """
    return isinstance(exc, RuntimeError) and _MISSING_TENANT_MESSAGE in str(exc)


@contextlib.asynccontextmanager
async def get_async_session():
    """Yield an async SQLAlchemy session for the current tenant database."""
    db = await get_database()
    async with db.async_session_factory() as session:
        yield session


@contextlib.asynccontextmanager
async def tenant_session_scope(session: AsyncSession | None) -> AsyncIterator[AsyncSession]:
    """``session_scope`` against the current tenant: join the caller's session, or open one for the call (QRY-1)."""
    if session is not None:
        yield session
        return
    async with get_async_session() as owned_session:
        yield owned_session


@contextlib.asynccontextmanager
async def tenant_write_scope(session: AsyncSession | None) -> AsyncIterator[AsyncSession]:
    """``write_scope`` against the current tenant: join the caller's open transaction, or own one for the block."""
    if session is not None:
        require_open_transaction(session)
        yield session
        return
    async with get_async_session() as owned_session, owned_session.begin():
        yield owned_session


@contextlib.asynccontextmanager
async def tenant_asyncpg_connection() -> AsyncIterator[asyncpg.Connection]:
    """Yield the raw asyncpg connection under an admitted session of the current tenant.

    The lease is an ordinary ``get_async_session`` lease, so the tenant admission limit and the
    pool budget cover it. The caller owns transactions on the yielded connection: statements
    outside ``connection.transaction()`` run in autocommit, and ``SET LOCAL`` needs one.
    """
    async with get_async_session() as session:
        connection = await session.connection()
        raw = await connection.get_raw_connection()
        yield cast(asyncpg.Connection, raw.driver_connection)


async def close_database() -> None:
    """Close all database connections (tenant-scoped)."""
    await _active_tenant_database_registry().shutdown()
    registry_reset = await _active_tenant_database_registry().reset_after_shutdown()
    logger.info(
        "Tenant database connections closed",
        event="database.registry.closed",
        data={"registry_reset": registry_reset},
    )
    await readiness_database.close()


async def _health_check_unscoped_database() -> bool:
    """Check database reachability before a request/worker has selected a tenant."""
    db = await _healthcheck_database()
    return await probe_database(db)


async def health_check_database() -> bool:
    """
    Check if the database is reachable.

    Returns:
        True if the database answers, False if it is unreachable (transient
        connectivity loss).

    Raises:
        RuntimeError: For misconfiguration or capacity faults (missing
            ``DATABASE_URL``, tenant-instance cache at capacity). These are hard
            faults and must not be masked as transient unreachability.
    """
    try:
        db = await get_database()
    except RuntimeError as e:
        if not _is_missing_tenant_error(e):
            logger.error(
                "Database hard fault (config/capacity), surfacing instead of reporting unhealthy",
                event="database.health_check.hard_fault",
                data=exception_log_data(e),
            )
            raise
        try:
            return await _health_check_unscoped_database()
        except DATABASE_CONNECTIVITY_ERRORS as fallback_error:
            logger.warning(
                "Database health check failed",
                event="database.health_check.failed",
                data=exception_log_data(fallback_error),
            )
            return False
    except DATABASE_CONNECTIVITY_ERRORS as e:
        logger.warning(
            "Database health check failed",
            event="database.health_check.failed",
            data=exception_log_data(e),
        )
        return False

    try:
        return await probe_database(db)
    except DATABASE_CONNECTIVITY_ERRORS as e:
        logger.warning(
            "Database health check failed",
            event="database.health_check.failed",
            data=exception_log_data(e),
        )
        return False


async def _readiness_database() -> database.PostgreSQLDatabase:
    try:
        return await get_database()
    except RuntimeError as exc:
        if not _is_missing_tenant_error(exc):
            logger.error(
                "Database hard fault (config/capacity) during readiness check, surfacing instead of masking",
                event="database.readiness_check.hard_fault",
                data=exception_log_data(exc),
            )
            raise
        return await _healthcheck_database()


async def check_migrations_current() -> bool:
    """Return whether the database satisfies every migration required by this code.

    A revision known to this checkout but different from its head is behind or
    divergent and is not ready. An unknown applied revision is a newer head
    produced by a later deployment; accepting it keeps the previous task
    revision available for ECS rolling-deployment rollback. Compatible
    migrations must therefore remain backward-compatible with the immediately
    previous application revision.
    """
    try:
        plan = build_migration_plan()

        db = await _readiness_database()
        async with db.async_session_factory() as session:
            if uses_fleet_readiness():
                return await fleet_migrations_current(session, plan, dict(envvars.process_environment()))
            return await database_migrations_current(session, plan)
    except ExtensionMigrationError as exc:
        logger.error(
            "Migration readiness configuration is invalid",
            event="database.migration_readiness.config_invalid",
            data=exception_log_data(exc),
        )
        return False
    except DATABASE_CONNECTIVITY_ERRORS as exc:
        logger.warning(
            "Migration readiness check failed",
            event="database.migration_readiness.failed",
            data=exception_log_data(exc),
        )
        return False


# Export the main functions
__all__ = [
    "DATABASE_CONNECTIVITY_ERRORS",
    "get_database",
    "get_async_session",
    "close_database",
    "health_check_database",
    "check_migrations_current",
    "parse_database_url",
    "create_database_instance",
    "set_current_tenant",
    "get_current_tenant",
    "get_initialized_tenants",
]


async def probe_database(database_instance: database.PostgreSQLDatabase) -> bool:
    """Check if the database is healthy and reachable."""
    try:
        async with session_scope(database_instance, None) as session:
            result = await session.execute(text("SELECT 1"))
            return result.scalar() == 1
    except (ConnectionError, RuntimeError, OSError, SQLAlchemyError) as e:
        logger.warning("Database health check failed", event="database.health_check.failed", data={"error": str(e)})
        return False
