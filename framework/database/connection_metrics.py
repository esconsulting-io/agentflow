"""Physical connection lifecycle metrics, independent of session admission.

Pool checkouts include reuse and must not be reported as connection creation.
These listeners observe driver attempts and successful opens without wrapping
or replacing the driver. No connection strings, SQL, or exception text is emitted.
"""

import time
from typing import Any

from sqlalchemy import Engine, event

from framework.observability.metrics import safe_histogram, safe_increment

_CONNECT_STARTED = "agentflow_physical_connect_started"


def install_connection_metrics(engine: Engine) -> None:
    """Install once on a newly created engine, before its first connection."""

    @event.listens_for(engine, "do_connect")
    def on_attempt(_dialect: Any, record: Any, _args: Any, _kwargs: Any) -> None:
        record.info[_CONNECT_STARTED] = time.perf_counter()
        safe_increment("database.connection.attempt", include_tenant=False)

    @event.listens_for(engine, "connect")
    def on_connect(_connection: Any, record: Any) -> None:
        started = record.info.pop(_CONNECT_STARTED, None)
        safe_increment("database.connection.opened", include_tenant=False)
        if started is not None:
            safe_histogram("database.connection.open_seconds", time.perf_counter() - started, include_tenant=False)

    @event.listens_for(engine, "close")
    def on_close(_connection: Any, _record: Any) -> None:
        safe_increment("database.connection.closed", include_tenant=False)

    @event.listens_for(engine, "invalidate")
    def on_invalidate(_connection: Any, _record: Any, _exception: Any) -> None:
        safe_increment("database.connection.invalidated", include_tenant=False)
