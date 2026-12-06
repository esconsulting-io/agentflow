"""Explicit read-only SQL for operator audits before runtime schema admission."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from config import environment as envvars
from framework.database.base import (
    asyncpg_pgbouncer_connect_args,
    db_pgbouncer_mode_enabled,
    with_pgbouncer_dialect_args,
)
from framework.database_endpoint import DatabaseEndpoint
from framework.tenant_discovery import reject_control_database_tenants


@asynccontextmanager
async def readonly_tenant_connection(tenant: str) -> AsyncIterator[AsyncConnection]:
    """Inspect an explicitly selected database without provisioning or admitting runtime work.

    Older schemas must remain inspectable before an upgrade. PostgreSQL enforces
    read-only transactions and bounded statements; an audit owns one connection
    and releases it even when its SQL fails or the task is cancelled.
    """
    reject_control_database_tenants([tenant], envvars.process_environment())
    pgbouncer_mode = db_pgbouncer_mode_enabled()
    url = DatabaseEndpoint.from_env().url_for(tenant).render_as_string(hide_password=False)
    engine = create_async_engine(
        with_pgbouncer_dialect_args(url, pgbouncer_mode),
        poolclass=NullPool,
        # ERR-4: row values stay out of exception text and logs.
        hide_parameters=True,
        connect_args={
            **asyncpg_pgbouncer_connect_args(pgbouncer_mode),
            "timeout": 10,
            "command_timeout": 30,
            "server_settings": {
                "timezone": "UTC",
            },
        },
    )
    try:
        async with engine.connect() as connection, connection.begin():
            await connection.execute(text("SET TRANSACTION READ ONLY"))
            # Only UTC uses the runtime's tracked startup setting. Keep bounds
            # local to this transaction without requiring proxy configuration.
            await connection.execute(
                text(
                    "SELECT set_config('statement_timeout', '30000', true), "
                    "set_config('lock_timeout', '1000', true), "
                    "set_config('idle_in_transaction_session_timeout', '30000', true)"
                )
            )
            yield connection
    finally:
        await engine.dispose()
