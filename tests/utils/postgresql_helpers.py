from __future__ import annotations

from typing import Any

from sqlalchemy.dialects import postgresql

from agentflow_core.database.base import DatabaseConfig
from agentflow_core.database.postgresql import PostgreSQLSessionPool

DEFAULT_POSTGRESQL_TEST_DSN = "postgresql+asyncpg://example/db"


def make_postgresql_db(connection_string: str = DEFAULT_POSTGRESQL_TEST_DSN) -> PostgreSQLSessionPool:
    return PostgreSQLSessionPool(
        DatabaseConfig(
            database_type="postgresql",
            connection_string=connection_string,
        )
    )


def compile_postgresql_sql(statement: Any) -> str:
    return str(
        statement.compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )
