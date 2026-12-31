"""Per-tenant PostgreSQL engine and session factory lifecycle."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker as sessionmaker, create_async_engine

from agentflow_core.database.asyncpg_dialect import pooled_asyncpg_url
from agentflow_core.database.base import (
    DatabaseConfig,
    asyncpg_pgbouncer_connect_args,
    with_pgbouncer_dialect_args,
)
from agentflow_core.database.connection_metrics import install_connection_metrics
from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()


class PostgreSQLSessionPool:
    """Own the tenant connection pool and expose its managed session factory."""

    def __init__(self, config: DatabaseConfig):
        self.config = config
        self.engine: AsyncEngine | None = None
        self._async_session_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]] | None = None

    @property
    def async_session_factory(self) -> Callable[[], AbstractAsyncContextManager[AsyncSession]]:
        """Session factory — raises if database not initialized."""
        if self._async_session_factory is None:
            raise RuntimeError("Database not initialized — call initialize() first")
        return self._async_session_factory

    @async_session_factory.setter
    def async_session_factory(self, factory: Callable[[], AbstractAsyncContextManager[AsyncSession]]) -> None:
        """Install a call-compatible managed session factory owned by the tenant registry."""
        self._async_session_factory = factory

    async def initialize(self) -> None:
        """Initialize the PostgreSQL connection and schema."""
        engine: AsyncEngine | None = None
        try:
            engine = create_async_engine(
                pooled_asyncpg_url(
                    with_pgbouncer_dialect_args(self.config.connection_string, self.config.pgbouncer_mode)
                ),
                pool_size=self.config.pool_size,
                max_overflow=self.config.max_overflow,
                pool_timeout=self.config.pool_timeout,
                pool_recycle=self.config.pool_recycle,
                pool_pre_ping=self.config.pool_pre_ping,
                pool_use_lifo=self.config.pool_use_lifo,
                echo=self.config.echo,
                hide_parameters=True,  # ERR-4: row values stay out of exception text and logs.
                connect_args={
                    **asyncpg_pgbouncer_connect_args(self.config.pgbouncer_mode),
                    "server_settings": {"timezone": "UTC"},
                },
            )

            session_factory = sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
            self.engine = engine
            self._async_session_factory = session_factory

            pool_id = install_connection_metrics(
                engine.sync_engine,
                pool_settings={
                    "retained_size": self.config.pool_size,
                    "max_overflow": self.config.max_overflow,
                    "timeout_seconds": self.config.pool_timeout,
                    "recycle_seconds": self.config.pool_recycle,
                    "pre_ping": self.config.pool_pre_ping,
                    "lifo": self.config.pool_use_lifo,
                    "pgbouncer_mode": self.config.pgbouncer_mode,
                },
            )

            # Tables come from Alembic migrations only, never SQLAlchemy auto-creation, so the two cannot conflict.

            logger.debug(
                "PostgreSQL database initialized successfully "
                f"(pool_size={self.config.pool_size}, max_overflow={self.config.max_overflow}, "
                f"pool_timeout={self.config.pool_timeout}, pool_recycle={self.config.pool_recycle}, "
                f"pool_pre_ping={self.config.pool_pre_ping}, pool_use_lifo={self.config.pool_use_lifo}, "
                f"pgbouncer_mode={self.config.pgbouncer_mode})",
                event="database.pool.initialized",
                data={"pool_id": pool_id},
            )

        except Exception as e:
            if engine is not None:
                await engine.dispose()
                self.engine = None
                self._async_session_factory = None
            e.add_note("Failed to initialize PostgreSQL database")
            raise

    async def close(self) -> None:
        """Close the database connection."""
        if self.engine:
            await self.engine.dispose()
            self.engine = None
            self._async_session_factory = None
            logger.debug("PostgreSQL database connection closed", event="database.pool.closed")
