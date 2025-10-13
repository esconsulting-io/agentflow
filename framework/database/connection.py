"""
Database connection management for AgentFlow.

This module provides a centralized way to get database instances and manage
connections across different database backends. Gracefully handles missing DATABASE_URL.
"""

import os
from urllib.parse import urlparse

from framework.database.base import DatabaseConfig, DatabaseInterface
from framework.database.postgresql import PostgreSQLDatabase
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

# Global database instance
_database_instance: DatabaseInterface | None = None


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


async def get_database() -> DatabaseInterface | None:
    """
    Get the global database instance, creating it if necessary.

    Returns None if DATABASE_URL is not set (graceful degradation).
    """
    global _database_instance

    if _database_instance is None:
        # Get database URL from environment
        database_url = os.getenv("DATABASE_URL")
        if not database_url:
            logger.debug("DATABASE_URL not set, database persistence disabled")
            return None

        try:
            # Parse configuration
            config = parse_database_url(database_url)

            # Create and initialize database instance
            _database_instance = create_database_instance(config)
            await _database_instance.initialize()

            logger.info(f"Database initialized: {config.database_type}")
        except Exception as e:
            logger.error(f"Failed to initialize database: {e}")
            logger.warning("Database persistence disabled, falling back to in-memory storage")
            return None

    return _database_instance


async def close_database() -> None:
    """Close the global database connection."""
    global _database_instance

    if _database_instance is not None:
        await _database_instance.close()
        _database_instance = None
        logger.info("Database connection closed")


async def health_check_database() -> bool:
    """Check if the database is healthy."""
    try:
        db = await get_database()
        if db is None:
            logger.debug("Database not configured")
            return False
        return await db.health_check()
    except Exception as e:
        logger.error(f"Database health check failed: {e}")
        return False


# Context manager for database operations
class DatabaseSession:
    """Context manager for database operations with automatic cleanup."""

    def __init__(self):
        self.db: DatabaseInterface | None = None

    async def __aenter__(self) -> DatabaseInterface | None:
        self.db = await get_database()
        return self.db

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        # Database instance is managed globally, so no cleanup needed here
        pass


# Utility functions for common database operations
async def ensure_database_initialized() -> bool:
    """
    Ensure the database is initialized and ready for use.

    Returns True if database is ready, False if not configured.
    """
    try:
        db = await get_database()
        if db is None:
            logger.info("Database not configured, using in-memory storage")
            return False

        if not await db.health_check():
            logger.warning("Database health check failed")
            return False

        logger.info("Database is ready")
        return True
    except Exception as e:
        logger.error(f"Failed to initialize database: {e}")
        return False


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
