"""Explicit read-only SQL for operator audits before runtime schema admission."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from agentflow_core.config import environment as envvars
from agentflow_core.database.base import (
    asyncpg_pgbouncer_connect_args,
    db_pgbouncer_mode_enabled,
    with_pgbouncer_dialect_args,
)
from agentflow_core.database.bounded_transaction import TimeoutProfile, apply_profile
from agentflow_core.database.tenant_names import reject_control_database_tenants
from agentflow_core.database_endpoint import DatabaseEndpoint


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
            await apply_profile(connection, TimeoutProfile.OPERATOR_AUDIT)
            yield connection
    finally:
        await engine.dispose()
