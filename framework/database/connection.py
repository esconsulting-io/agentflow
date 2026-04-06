"""
Database connection management for AgentFlow.

This module provides a centralized way to get database instances and manage
connections across different database backends. Database is required for all operations.
"""

import asyncio
import os
import re
from contextvars import ContextVar
from urllib.parse import urlparse, urlunparse

from framework.database.base import DatabaseConfig, DatabaseInterface
from framework.database.postgresql import PostgreSQLDatabase
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

#
# Database-per-tenant support
#
# When a tenant name is present in the current request/task context, we create
# (and cache) a tenant-scoped database instance whose DATABASE_URL points at
# that tenant's database.
_current_tenant: ContextVar[str | None] = ContextVar("agentflow_current_tenant", default=None)
_tenant_database_instances: dict[str, DatabaseInterface] = {}
_tenant_init_locks: dict[str, asyncio.Lock] = {}
_tenant_init_locks_guard = asyncio.Lock()


_VALID_TENANT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")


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


def set_current_tenant(tenant_name: str | None) -> None:
    """Set the current tenant name for this request/task context."""
    if tenant_name is None:
        _current_tenant.set(None)
        return
    tenant_name = validate_tenant_name(tenant_name)
    _current_tenant.set(tenant_name)


def get_current_tenant() -> str | None:
    """Get the current tenant name for this request/task context."""
    return _current_tenant.get()


def get_initialized_tenants() -> list[str]:
    """Return tenant names with initialized database instances in this process."""
    return list(_tenant_database_instances.keys())


async def _get_tenant_lock(tenant_name: str) -> asyncio.Lock:
    """Get/create a per-tenant initialization lock."""
    async with _tenant_init_locks_guard:
        lock = _tenant_init_locks.get(tenant_name)
        if lock is None:
            lock = asyncio.Lock()
            _tenant_init_locks[tenant_name] = lock
        return lock


def _build_tenant_database_url(tenant_name: str) -> str:
    """
    Build a tenant-scoped DATABASE_URL (db name == tenant_name).

    Priority:
    - Use AURORA_* env vars (Syncly-aligned)
    - Else fall back to rewriting DATABASE_URL
    """
    tenant_name = validate_tenant_name(tenant_name)
    host = os.getenv("AURORA_ENDPOINT")
    username = os.getenv("AURORA_USERNAME")
    password = os.getenv("AURORA_PASSWORD")
    port = os.getenv("AURORA_PORT", "5432")

    if host and username and password is not None:
        from urllib.parse import quote_plus

        encoded_password = quote_plus(password)
        return f"postgresql+asyncpg://{username}:{encoded_password}@{host}:{port}/{tenant_name}"

    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL environment variable is required but not set.")

    # Normalize scheme to asyncpg
    if database_url.startswith("postgresql://") and "+asyncpg" not in database_url:
        database_url = database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    elif database_url.startswith("postgres://"):
        database_url = database_url.replace("postgres://", "postgresql+asyncpg://", 1)

    parsed = urlparse(database_url)
    return urlunparse(parsed._replace(path=f"/{tenant_name}"))


def parse_database_url(database_url: str) -> DatabaseConfig:
    """Parse a database URL and return appropriate configuration."""
    parsed = urlparse(database_url)

    if parsed.scheme in ("postgresql", "postgres", "postgresql+asyncpg"):
        # Convert to asyncpg if using standard postgresql:// scheme
        if database_url.startswith("postgresql://") and "+asyncpg" not in database_url:
            database_url = database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
        elif database_url.startswith("postgres://"):
            database_url = database_url.replace("postgres://", "postgresql+asyncpg://", 1)

        # Connection math for multi-replica deployment:
        # Total PG connections = replicas * tenants * (pool_size + max_overflow)
        # E.g. 4 replicas * 20 tenants * 15 = 1,200 connections.
        # Aurora max_connections scales with instance size (~2000 for db.r6g.large).
        # Tune via DB_POOL_SIZE / DB_MAX_OVERFLOW env vars.
        return DatabaseConfig(
            database_type="postgresql",
            connection_string=database_url,
            pool_size=int(os.getenv("DB_POOL_SIZE", "5")),
            max_overflow=int(os.getenv("DB_MAX_OVERFLOW", "10")),
            pool_timeout=int(os.getenv("DB_POOL_TIMEOUT", "30")),
            pool_recycle=int(os.getenv("DB_POOL_RECYCLE", "3600")),
            echo=os.getenv("DB_ECHO", "false").lower() == "true",
        )
    elif parsed.scheme == "snowflake":
        # Future implementation for Snowflake
        raise NotImplementedError("Snowflake database support not yet implemented")
    elif parsed.scheme in ("sqlite", "sqlite+aiosqlite"):
        # Future implementation for SQLite
        raise NotImplementedError("SQLite database support not yet implemented")
    else:
        raise ValueError(f"Unsupported database scheme: {parsed.scheme}")


def create_database_instance(config: DatabaseConfig) -> DatabaseInterface:
    """Create a database instance based on configuration."""
    if config.database_type == "postgresql":
        return PostgreSQLDatabase(config)
    elif config.database_type == "snowflake":
        # Future: return SnowflakeDatabase(config)
        raise NotImplementedError("Snowflake database support not yet implemented")
    elif config.database_type == "sqlite":
        # Future: return SQLiteDatabase(config)
        raise NotImplementedError("SQLite database support not yet implemented")
    else:
        raise ValueError(f"Unsupported database type: {config.database_type}")


async def get_database() -> DatabaseInterface:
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
    tenant_name = get_current_tenant() or os.getenv("TENANT")
    if not tenant_name:
        # Local/dev convenience: if TENANT isn't explicitly set, default to the
        # database name embedded in DATABASE_URL (path component).
        try:
            database_url = os.getenv("DATABASE_URL", "")
            parsed = urlparse(database_url)
            tenant_name = (parsed.path or "").lstrip("/") or None
        except (ConnectionError, RuntimeError, OSError):
            tenant_name = None
    if not tenant_name:
        raise RuntimeError("Tenant is required. Set tenant via Auth0 request context or set TENANT env var.")

    existing = _tenant_database_instances.get(tenant_name)
    if existing is not None:
        return existing

    lock = await _get_tenant_lock(tenant_name)
    async with lock:
        existing = _tenant_database_instances.get(tenant_name)
        if existing is not None:
            return existing

        tenant_url = _build_tenant_database_url(tenant_name)
        config = parse_database_url(tenant_url)
        instance = create_database_instance(config)
        await instance.initialize()
        _tenant_database_instances[tenant_name] = instance
        logger.info(f"Tenant database initialized: {tenant_name}")
        return instance


async def close_database() -> None:
    """Close all database connections (tenant-scoped)."""
    if _tenant_database_instances:
        for tenant_name, db in list(_tenant_database_instances.items()):
            try:
                await db.close()
            except (ConnectionError, RuntimeError, OSError) as e:
                logger.warning(f"Failed closing tenant database '{tenant_name}': {e}")
        _tenant_database_instances.clear()
        logger.info("Tenant database connections closed")


async def health_check_database() -> bool:
    """
    Check if the database is healthy.

    Returns:
        True if database is healthy, False otherwise.

    Raises:
        RuntimeError: If database is not configured.
    """
    try:
        db = await get_database()
        return await db.health_check()
    except (ConnectionError, RuntimeError, OSError) as e:
        logger.error(f"Database health check failed: {e}")
        return False


# Export the main functions
__all__ = [
    "get_database",
    "close_database",
    "health_check_database",
    "parse_database_url",
    "create_database_instance",
    "set_current_tenant",
    "get_current_tenant",
    "get_initialized_tenants",
]
