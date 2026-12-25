"""AgentFlow's pooled asyncpg checkout probe."""

from typing import Any

from sqlalchemy.dialects import registry
from sqlalchemy.dialects.postgresql.asyncpg import PGDialect_asyncpg
from sqlalchemy.engine import URL, make_url


class AgentFlowAsyncpgDialect(PGDialect_asyncpg):
    supports_statement_cache = True

    def do_ping(self, dbapi_connection: Any) -> bool:
        # The upstream probe uses a prepared fetch inside BEGIN/ROLLBACK
        # for PgBouncer transaction pooling. Argument-free asyncpg execute
        # uses the simple query protocol and needs neither round trip.
        try:
            dbapi_connection.run_async(lambda connection: connection.execute("SELECT 1"))
        except Exception as exc:  # noqa: BLE001 — mirror asyncpg adapter error handling
            # Use the same asyncpg-to-DBAPI translation as the upstream ping.
            # The pool still detects disconnects and replaces stale sockets.
            dbapi_connection._handle_exception(exc)
            raise  # _handle_exception always raises; keep the original if it ever returns
        return True


registry.register("postgresql.agentflow_asyncpg", __name__, "AgentFlowAsyncpgDialect")


def pooled_asyncpg_url(connection_string: str) -> URL:
    url = make_url(connection_string)
    if url.drivername == "postgresql+asyncpg":
        return url.set(drivername="postgresql+agentflow_asyncpg")
    return url
