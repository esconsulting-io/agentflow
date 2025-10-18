"""
Database connection management for AgentFlow.

This module provides a centralized way to get database instances and manage
connections across different database backends. Database is required for all operations.
"""

import os
from urllib.parse import urlparse

from framework.database.base import DatabaseConfig, DatabaseInterface
from framework.database.postgresql import PostgreSQLDatabase
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

# Global database instance
_database_instance: DatabaseInterface | None = None
_initialization_attempted = False


def parse_database_url(database_url: str) -> DatabaseConfig:
    """Parse a database URL and return appropriate configuration."""
    parsed = urlparse(database_url)

    if parsed.scheme in ("postgresql", "postgres", "postgresql+asyncpg"):
        # Convert to asyncpg if using standard postgresql:// scheme
        if database_url.startswith("postgresql://") and "+asyncpg" not in database_url:
            database_url = database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
        elif database_url.startswith("postgres://"):
            database_url = database_url.replace("postgres://", "postgresql+asyncpg://", 1)

        return DatabaseConfig(
            database_type="postgresql",
            connection_string=database_url,
            pool_size=int(os.getenv("DB_POOL_SIZE", "10")),
            max_overflow=int(os.getenv("DB_MAX_OVERFLOW", "20")),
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
    Get the global database instance, creating it if necessary.

    Raises:
        RuntimeError: If DATABASE_URL is not set or database initialization fails.

    Returns:
        Initialized database instance.
    """
    global _database_instance, _initialization_attempted

    if _database_instance is None and not _initialization_attempted:
        _initialization_attempted = True

        # Get database URL from environment
        database_url = os.getenv("DATABASE_URL")
        if not database_url:
            raise RuntimeError(
                "DATABASE_URL environment variable is required but not set. "
                "Set it to a valid PostgreSQL connection string (e.g., "
                "postgresql://user:pass@localhost:5432/agentflow)"
            )

        try:
            # Parse configuration
            config = parse_database_url(database_url)

            # Create and initialize database instance
            _database_instance = create_database_instance(config)
            await _database_instance.initialize()

            logger.info(f"Database initialized: {config.database_type}")
        except Exception as e:
            logger.error(f"Failed to initialize database: {e}")
            raise RuntimeError(f"Database initialization failed: {e}") from e

    if _database_instance is None:
        raise RuntimeError("Database instance is None after initialization attempt")

    return _database_instance


async def close_database() -> None:
    """Close the global database connection."""
    global _database_instance

    if _database_instance is not None:
        await _database_instance.close()
        _database_instance = None
        logger.info("Database connection closed")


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
    except Exception as e:
        logger.error(f"Database health check failed: {e}")
        return False


# Context manager for database operations
class DatabaseSession:
    """Context manager for database operations with automatic cleanup."""

    def __init__(self):
        self.db: DatabaseInterface | None = None

    async def __aenter__(self) -> DatabaseInterface:
        self.db = await get_database()
        return self.db

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        # Database instance is managed globally, so no cleanup needed here
        pass


# Utility functions for common database operations
async def ensure_database_initialized() -> bool:
    """
    Ensure the database is initialized and ready for use.

    Returns:
        True if database is ready, False if health check fails.

    Raises:
        RuntimeError: If DATABASE_URL is not set or initialization fails.
    """
    db = await get_database()  # This will raise if not configured

    if not await db.health_check():
        logger.warning("Database health check failed")
        return False

    logger.info("Database is ready")
    return True


def get_database_config_from_env() -> DatabaseConfig | None:
    """Get database configuration from environment variables."""
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        logger.debug("DATABASE_URL not set")
        return None

    return parse_database_url(database_url)


def is_database_configured() -> bool:
    """Check if database is configured via environment variables."""
    return os.getenv("DATABASE_URL") is not None


# Export the main functions
__all__ = [
    "get_database",
    "close_database",
    "health_check_database",
    "DatabaseSession",
    "ensure_database_initialized",
    "parse_database_url",
    "create_database_instance",
    "get_database_config_from_env",
    "is_database_configured",
]
