"""
Database connection management for AgentFlow.

This module provides a centralized way to get database instances and manage
tenant-scoped PostgreSQL connections. Database is required for all operations.
"""

import asyncio
from collections.abc import AsyncIterator
import contextlib
from contextvars import ContextVar, Token
import os
import re
from typing import cast

import asyncpg
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine.url import URL, make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.base import (
    DB_MAX_OVERFLOW_DEFAULT,
    DB_POOL_SIZE_DEFAULT,
    DatabaseConfig,
    db_pgbouncer_mode_enabled,
    parse_env_bool,
    parse_env_int,
)
from framework.database.postgresql import PostgreSQLDatabase
from framework.database.tenant_registry import TenantDatabaseRegistry, TenantDatabaseRegistrySettings
from framework.extensions.migrations import ExtensionMigrationError, build_migration_plan
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

#
# Database-per-tenant support
#
# When a tenant name is present in the current request/task context, we create
# (and cache) a tenant-scoped database instance whose DATABASE_URL points at
# that tenant's database.
_current_tenant: ContextVar[str | None] = ContextVar("agentflow_current_tenant", default=None)
_healthcheck_database_instance: PostgreSQLDatabase | None = None
_healthcheck_database_lock = asyncio.Lock()
MAX_TENANT_DATABASE_INSTANCES = int(os.getenv("MAX_TENANT_DATABASE_INSTANCES", "200"))
# Errors that mean "the database is unreachable right now" — safe to report as
# unhealthy/not-ready and retry. ``RuntimeError`` is deliberately excluded: it is
# also how ``get_database()`` signals misconfiguration/capacity faults (missing
# ``DATABASE_URL``, tenant-instance cache at capacity, "Tenant is required"),
# which must surface as hard faults rather than be masked as transient
# connectivity loss. Only the "Tenant is required" case is benign and is routed
# to the unscoped fallback via ``_is_missing_tenant_error``.
DATABASE_CONNECTIVITY_ERRORS = (ConnectionError, OSError, SQLAlchemyError)
_MISSING_TENANT_MESSAGE = "Tenant is required"
_VALID_TENANT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_POSTGRESQL_IDENTIFIER_PREPARER = postgresql.dialect().identifier_preparer


def validate_tenant_name(name: str) -> str:
    """Validate and normalize a tenant name for use as a database name.

    Raises ValueError if the name contains unsafe characters.
    """
    name = name.strip().lower()
    if not _VALID_TENANT_RE.match(name):
        raise ValueError(
            f"Invalid tenant name '{name}': must be 1-63 lowercase alphanumeric, hyphen, or underscore characters"
        )
    return name


def set_current_tenant(tenant_name: str | None) -> Token[str | None]:
    """Set the current tenant name for this request/task context."""
    if tenant_name is None:
        return _current_tenant.set(None)
    tenant_name = validate_tenant_name(tenant_name)
    return _current_tenant.set(tenant_name)


def get_current_tenant() -> str | None:
    """Get the current tenant name for this request/task context."""
    return _current_tenant.get()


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
        _current_tenant.reset(token)


def get_initialized_tenants() -> list[str]:
    """Return a snapshot of tenant names with initialized database instances in this process."""
    return list(_tenant_database_registry.instances.copy())


def _build_tenant_database_url(tenant_name: str) -> str:
    """
    Build a tenant-scoped DATABASE_URL (db name == tenant_name).

    Priority:
    - Use AURORA_* env vars (core API-aligned)
    - Else fall back to rewriting DATABASE_URL
    """
    tenant_name = validate_tenant_name(tenant_name)
    host = os.getenv("AURORA_ENDPOINT")
    username = os.getenv("AURORA_USERNAME")
    password = os.getenv("AURORA_PASSWORD")
    port = os.getenv("AURORA_PORT", "5432")

    if host and username and password is not None:
        url = URL.create(
            drivername="postgresql+asyncpg",
            username=username,
            password=password,
            host=host,
            port=int(port),
            database=tenant_name,
        )
        return url.render_as_string(hide_password=False)

    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL environment variable is required but not set.")

    parsed = make_url(database_url)
    if parsed.drivername in ("postgresql", "postgres"):
        parsed = parsed.set(drivername="postgresql+asyncpg")
    parsed = parsed.set(database=tenant_name)
    return parsed.render_as_string(hide_password=False)


def _build_healthcheck_database_url() -> str:
    """Build a DSN for readiness checks when no tenant context is bound."""
    database_url = os.getenv("DATABASE_URL")
    if database_url:
        parsed = make_url(database_url)
        if parsed.drivername in ("postgresql", "postgres"):
            parsed = parsed.set(drivername="postgresql+asyncpg")
        return parsed.render_as_string(hide_password=False)

    host = os.getenv("AURORA_ENDPOINT")
    username = os.getenv("AURORA_USERNAME")
    password = os.getenv("AURORA_PASSWORD")
    port = os.getenv("AURORA_PORT", "5432")

    if host and username and password is not None:
        database = os.getenv("DB_HEALTHCHECK_DATABASE", "postgres").strip() or "postgres"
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
    # floor (DB_POOL_SIZE default 5). The managed registry's
    # DB_TENANT_ADMISSION_LIMIT (default 12) gates concurrent leases per tenant
    # and MUST stay <= pool_size + max_overflow — validated when the managed
    # registry is constructed with DB_TENANT_REGISTRY_ENABLED on — so
    # saturation beyond the limit still fails fast with a retryable 503
    # instead of queueing up to DB_POOL_TIMEOUT.
    #
    # Sizing recipe when tuning per environment: set the admission limit from
    # demand (p95 concurrent in-flight turns for the busiest tenant x ~1.5
    # connections per turn, plus ~30% headroom), set pool + overflow >= that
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
        pool_pre_ping=parse_env_bool("DB_POOL_PRE_PING", True),
        pool_use_lifo=parse_env_bool("DB_POOL_USE_LIFO", True),
        echo=parse_env_bool("DB_ECHO", False),
        pgbouncer_mode=db_pgbouncer_mode_enabled(),
    )


def create_database_instance(config: DatabaseConfig) -> PostgreSQLDatabase:
    """Create the configured PostgreSQL database instance."""
    if config.database_type != "postgresql":
        raise ValueError(f"Unsupported database type: {config.database_type}")
    return PostgreSQLDatabase(config)


def _create_tenant_database(tenant_name: str) -> PostgreSQLDatabase:
    tenant_url = _build_tenant_database_url(tenant_name)
    return create_database_instance(parse_database_url(tenant_url))


_tenant_database_registry = TenantDatabaseRegistry(
    create_database=_create_tenant_database,
    max_instances=MAX_TENANT_DATABASE_INSTANCES,
    settings=TenantDatabaseRegistrySettings.from_env(),
)
# Compatibility for diagnostics/tests that inspect the process cache directly.
_tenant_database_instances = _tenant_database_registry.instances
_tenant_init_locks = _tenant_database_registry._creation_locks


def _reset_tenant_registry_for_testing() -> None:
    _tenant_database_registry.reset_for_testing()


def _parse_healthcheck_database_config() -> DatabaseConfig:
    """Return the unscoped readiness DB config without spending tenant pool capacity."""
    return parse_database_url(_build_healthcheck_database_url()).model_copy(
        update={
            "pool_size": 1,
            "max_overflow": 0,
        }
    )


async def _healthcheck_database() -> PostgreSQLDatabase:
    """Return the singleton unscoped readiness database instance."""
    global _healthcheck_database_instance
    async with _healthcheck_database_lock:
        if _healthcheck_database_instance is None:
            instance = create_database_instance(_parse_healthcheck_database_config())
            await instance.initialize()
            _healthcheck_database_instance = instance
        return _healthcheck_database_instance


def resolved_tenant_name() -> str | None:
    """Resolve the tenant identity exactly as ``get_database`` does.

    Request contexts carry the tenant in the ContextVar; single-tenant and
    operational entrypoints carry it in ``TENANT`` or, in any environment,
    in the database name of ``DATABASE_URL``. Anything that must agree with
    the storage layer about which tenant it is acting on (for example
    tenant-namespaced cache invalidation) resolves through this one chain
    rather than reading the ContextVar directly.
    """
    tenant_name = get_current_tenant() or os.getenv("TENANT")
    if not tenant_name:
        # Use the configured database when neither request context nor TENANT is set.
        database_url = os.getenv("DATABASE_URL", "")
        if database_url:
            try:
                tenant_name = make_url(database_url).database or None
            except (ArgumentError, ValueError):
                tenant_name = None
    return tenant_name


async def get_database() -> PostgreSQLDatabase:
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
    tenant_name = resolved_tenant_name()
    if not tenant_name:
        raise RuntimeError(f"{_MISSING_TENANT_MESSAGE}. Set tenant via Auth0 request context or set TENANT env var.")
    tenant_name = validate_tenant_name(tenant_name)

    try:
        # Preserve the established test/operator override surface while the
        # registry remains the single owner of capacity enforcement.
        _tenant_database_registry._max_instances = MAX_TENANT_DATABASE_INSTANCES
        return cast(PostgreSQLDatabase, await _tenant_database_registry.get_or_create(tenant_name))
    except Exception as e:
        logger.error(f"Failed to initialize database for tenant {tenant_name}: {e}")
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
    global _healthcheck_database_instance
    await _tenant_database_registry.shutdown()
    registry_reset = await _tenant_database_registry.reset_after_shutdown()
    logger.info(
        "Tenant database connections closed",
        event="database.registry.closed",
        data={"registry_reset": registry_reset},
    )
    if _healthcheck_database_instance is not None:
        try:
            await _healthcheck_database_instance.close()
        except DATABASE_CONNECTIVITY_ERRORS as e:
            logger.warning(f"Failed closing readiness database connection: {e}")
        _healthcheck_database_instance = None
        logger.info("Readiness database connection closed")


async def _health_check_unscoped_database() -> bool:
    """Check database reachability before a request/worker has selected a tenant."""
    db = await _healthcheck_database()
    return await db.health_check()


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
            logger.error(f"Database hard fault (config/capacity), surfacing instead of reporting unhealthy: {e}")
            raise
        try:
            return await _health_check_unscoped_database()
        except DATABASE_CONNECTIVITY_ERRORS as fallback_error:
            logger.warning(f"Database health check failed: {fallback_error}")
            return False
    except DATABASE_CONNECTIVITY_ERRORS as e:
        logger.warning(f"Database health check failed: {e}")
        return False

    try:
        return await db.health_check()
    except DATABASE_CONNECTIVITY_ERRORS as e:
        logger.warning(f"Database health check failed: {e}")
        return False


async def _readiness_database() -> PostgreSQLDatabase:
    try:
        return await get_database()
    except RuntimeError as exc:
        if not _is_missing_tenant_error(exc):
            logger.error(
                f"Database hard fault (config/capacity) during readiness check, surfacing instead of masking: {exc}"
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
        selects: list[str] = []
        for index, target in enumerate(plan.targets):
            if target.version_table_schema is None:
                version_table = "alembic_version"
            else:
                schema_identifier = _POSTGRESQL_IDENTIFIER_PREPARER.quote_identifier(target.version_table_schema)
                table_identifier = _POSTGRESQL_IDENTIFIER_PREPARER.quote_identifier("alembic_version")
                version_table = f"{schema_identifier}.{table_identifier}"
            selects.append(f"SELECT {index} AS target_index, version_num FROM {version_table}")

        db = await _readiness_database()
        async with db.async_session_factory() as session:
            result = await session.execute(sa.text(" UNION ALL ".join(selects)))
            applied_by_target: dict[int, set[str]] = {}
            for row in result.fetchall():
                applied_by_target.setdefault(int(row.target_index), set()).add(str(row.version_num))
        target_status: dict[str, str] = {}
        current = True
        for index, target in enumerate(plan.targets):
            applied = applied_by_target.get(index, set())
            if applied == {target.head}:
                target_status[target.target_id] = "current"
                continue
            if len(applied) == 1 and applied.isdisjoint(target.known_revisions):
                target_status[target.target_id] = "database_ahead"
                continue
            target_status[target.target_id] = "mismatch"
            current = False
        if not current:
            logger.warning(
                "Applied migration heads do not match the running code",
                event="readiness.migrations_mismatch",
                data={
                    "expected": {target.target_id: target.head for target in plan.targets},
                    "applied": {
                        plan.targets[index].target_id: sorted(versions) for index, versions in applied_by_target.items()
                    },
                    "status": target_status,
                },
            )
        elif any(status == "database_ahead" for status in target_status.values()):
            logger.warning(
                "Database migration heads are newer than the running code; readiness is preserved for rollback",
                event="readiness.migrations_database_ahead",
                data={
                    "expected": {target.target_id: target.head for target in plan.targets},
                    "applied": {
                        plan.targets[index].target_id: sorted(versions) for index, versions in applied_by_target.items()
                    },
                    "status": target_status,
                },
            )
        return current
    except ExtensionMigrationError as exc:
        logger.error(f"Migration readiness configuration is invalid: {exc}")
        return False
    except DATABASE_CONNECTIVITY_ERRORS as exc:
        logger.warning(f"Migration readiness check failed: {exc}")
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
