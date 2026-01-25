"""
Tenant-scoped database management for AgentFlow.

This module provides a Database class where each tenant gets their own PostgreSQL database.
"""

import os
from typing import Any, ClassVar

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy import text

from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class TenantDatabase:
    """
    PostgreSQL database connection manager that mirrors Syncly's Database class.
    
    Each tenant gets their own PostgreSQL database. The tenant name is used as the
    database name, providing complete data isolation between tenants.
    
    This class caches engine and session factory instances per tenant to avoid
    recreating connections for the same tenant within the same process.
    
    Attributes:
        tenant: The tenant name (also the database name)
    
    Class Attributes:
        _engine_cache: Static cache of AsyncEngine instances per tenant
        _session_factories: Static cache of async_sessionmaker instances per tenant
    
    Environment Variables:
        AURORA_ENDPOINT: PostgreSQL host (e.g., cluster.xxx.rds.amazonaws.com)
        AURORA_USERNAME: Database username
        AURORA_PASSWORD: Database password
        AURORA_PORT: Database port (default: 5432)
        
    Example:
        >>> db = TenantDatabase("acme_corp")
        >>> async with db.session() as session:
        ...     result = await session.execute(text("SELECT 1"))
    """
    
    # Static cache of engine instances per tenant (mirrors Syncly's sequelizeInstances)
    _engine_cache: ClassVar[dict[str, AsyncEngine]] = {}
    _session_factories: ClassVar[dict[str, async_sessionmaker[AsyncSession]]] = {}
    _initialized_tenants: ClassVar[set[str]] = set()
    
    def __init__(self, tenant: str | None = None):
        """
        Initialize database connection for a specific tenant.
        
        Args:
            tenant: Tenant name (used as database name). Falls back to 'seed' if not provided.
        
        Raises:
            ValueError: If tenant name is empty after stripping whitespace.
        """
        if not tenant:
            logger.warning("No tenant provided, falling back to 'seed'")
            tenant = "seed"
        
        tenant = tenant.strip()
        if not tenant:
            raise ValueError("Tenant name cannot be empty")
        
        self.tenant = tenant
        self._ensure_engine_exists()
    
    def _get_connection_params(self) -> dict[str, Any]:
        """
        Get database connection parameters from environment variables.
        
        Returns:
            Dict with host, username, password, port
            
        Raises:
            RuntimeError: If required environment variables are not set.
        """
        host = os.getenv("AURORA_ENDPOINT")
        username = os.getenv("AURORA_USERNAME")
        password = os.getenv("AURORA_PASSWORD")
        port = os.getenv("AURORA_PORT", "5432")
        
        if not host or not username or not password:
            # Fall back to DATABASE_URL parsing for backward compatibility
            database_url = os.getenv("DATABASE_URL")
            if database_url:
                # Extract components from DATABASE_URL
                # Format: postgresql+asyncpg://user:pass@host:port/dbname
                from urllib.parse import urlparse
                parsed = urlparse(database_url.replace("postgresql://", "postgresql+asyncpg://"))
                return {
                    "host": parsed.hostname or "localhost",
                    "username": parsed.username or "postgres",
                    "password": parsed.password or "",
                    "port": str(parsed.port or 5432),
                }
            
            raise RuntimeError(
                "Database configuration required. Set either:\n"
                "  - AURORA_ENDPOINT, AURORA_USERNAME, AURORA_PASSWORD (preferred)\n"
                "  - DATABASE_URL (fallback)"
            )
        
        return {
            "host": host,
            "username": username,
            "password": password,
            "port": port,
        }
    
    def _build_connection_string(self) -> str:
        """
        Build PostgreSQL connection URL with tenant as database name.
        
        The tenant name becomes the database name, providing complete isolation.
        
        Returns:
            Connection string in format: postgresql+asyncpg://user:pass@host:port/tenant
        """
        params = self._get_connection_params()
        
        # URL-encode password in case it contains special characters
        from urllib.parse import quote_plus
        encoded_password = quote_plus(params["password"])
        
        connection_string = (
            f"postgresql+asyncpg://{params['username']}:{encoded_password}"
            f"@{params['host']}:{params['port']}/{self.tenant}"
        )
        
        return connection_string
    
    def _ensure_engine_exists(self) -> None:
        """
        Ensure an engine exists for this tenant, creating one if necessary.
        """
        if self.tenant not in TenantDatabase._engine_cache:
            logger.debug(f"Creating new database engine for tenant '{self.tenant}'")
            
            connection_string = self._build_connection_string()
            
            # Create async engine with connection pooling
            engine = create_async_engine(
                connection_string,
                pool_size=int(os.getenv("DB_POOL_SIZE", "10")),
                max_overflow=int(os.getenv("DB_MAX_OVERFLOW", "20")),
                pool_timeout=int(os.getenv("DB_POOL_TIMEOUT", "30")),
                pool_recycle=int(os.getenv("DB_POOL_RECYCLE", "3600")),
                echo=os.getenv("DB_ECHO", "false").lower() == "true",
            )
            
            TenantDatabase._engine_cache[self.tenant] = engine
            
            # Create session factory for this tenant
            TenantDatabase._session_factories[self.tenant] = async_sessionmaker(
                bind=engine,
                class_=AsyncSession,
                expire_on_commit=False,
            )
            
            logger.info(f"Database engine created for tenant '{self.tenant}'")
    
    @property
    def engine(self) -> AsyncEngine:
        """Get the SQLAlchemy engine for this tenant."""
        return TenantDatabase._engine_cache[self.tenant]
    
    @property
    def session_factory(self) -> async_sessionmaker[AsyncSession]:
        """Get the session factory for this tenant."""
        return TenantDatabase._session_factories[self.tenant]
    
    def session(self) -> AsyncSession:
        """
        Create a new database session for this tenant.
        
        Use as an async context manager:
            async with db.session() as session:
                result = await session.execute(...)
                await session.commit()
        
        Returns:
            AsyncSession bound to this tenant's database.
        """
        return self.session_factory()
    
    async def health_check(self) -> bool:
        """
        Check if the database is healthy and reachable.
        
        Returns:
            True if database is accessible, False otherwise.
        """
        try:
            async with self.session() as session:
                result = await session.execute(text("SELECT 1"))
                return result.scalar() == 1
        except Exception as e:
            logger.error(f"Database health check failed for tenant '{self.tenant}': {e}")
            return False
    
    async def initialize(self) -> bool:
        """
        Initialize the database connection and verify connectivity.
        
        This is called once per tenant to verify the database exists and is accessible.
        Tables are created by Alembic migrations, not by this method.
        
        Returns:
            True if initialization successful, False otherwise.
        """
        if self.tenant in TenantDatabase._initialized_tenants:
            return True
        
        try:
            if await self.health_check():
                TenantDatabase._initialized_tenants.add(self.tenant)
                logger.info(f"Database initialized for tenant '{self.tenant}'")
                return True
            return False
        except Exception as e:
            logger.error(f"Failed to initialize database for tenant '{self.tenant}': {e}")
            return False
    
    @classmethod
    async def close_all(cls) -> None:
        """
        Close all cached database connections.
        
        Should be called during application shutdown.
        """
        for tenant, engine in cls._engine_cache.items():
            try:
                await engine.dispose()
                logger.debug(f"Closed database connection for tenant '{tenant}'")
            except Exception as e:
                logger.error(f"Error closing database for tenant '{tenant}': {e}")
        
        cls._engine_cache.clear()
        cls._session_factories.clear()
        cls._initialized_tenants.clear()
        logger.info("All tenant database connections closed")
    
    @classmethod
    async def close_tenant(cls, tenant: str) -> None:
        """
        Close the database connection for a specific tenant.
        
        Args:
            tenant: Tenant name whose connection should be closed.
        """
        if tenant in cls._engine_cache:
            try:
                await cls._engine_cache[tenant].dispose()
                del cls._engine_cache[tenant]
                del cls._session_factories[tenant]
                cls._initialized_tenants.discard(tenant)
                logger.info(f"Closed database connection for tenant '{tenant}'")
            except Exception as e:
                logger.error(f"Error closing database for tenant '{tenant}': {e}")
    
    @classmethod
    def get_active_tenants(cls) -> list[str]:
        """
        Get list of tenants with active database connections.
        
        Returns:
            List of tenant names with cached connections.
        """
        return list(cls._engine_cache.keys())
    
    def __repr__(self) -> str:
        return f"TenantDatabase(tenant='{self.tenant}')"


# Convenience function for getting a database instance
def get_tenant_db(tenant: str | None = None) -> TenantDatabase:
    """
    Get a TenantDatabase instance for the specified tenant.
    
    Args:
        tenant: Tenant name. If None, uses TENANT environment variable.
        
    Returns:
        TenantDatabase instance for the tenant.
        
    Raises:
        RuntimeError: If no tenant specified and TENANT env var not set.
    """
    if tenant is None:
        tenant = os.getenv("TENANT")
        if not tenant:
            raise RuntimeError(
                "No tenant specified. Either pass tenant parameter or set TENANT environment variable."
            )
    
    return TenantDatabase(tenant)
