"""Physical connection lifecycle metrics, independent of session admission.

Pool checkouts include reuse and must not be reported as connection creation.
These listeners observe driver attempts and successful opens without wrapping
or replacing the driver. No connection strings, SQL, or exception text is emitted.
"""

from collections.abc import Mapping
import hashlib
import time
from typing import Any
from uuid import uuid4

from sqlalchemy import Engine, event

from framework.observability.metrics import safe_histogram, safe_increment
from framework.observability.tracing import start_span

_CONNECT_STARTED = "agentflow_physical_connect_started"
_CHECKOUT_STARTED = "agentflow_checkout_started"
_BORROW_TAGS = "agentflow_borrow_tags"
_SOCKET_ID = "agentflow_socket_id"
_OPENED_AT = "agentflow_opened_at"
_USES = "agentflow_socket_uses"


def install_connection_metrics(
    engine: Engine, *, pool_settings: Mapping[str, str | int | float | bool | None] | None = None
) -> str:
    """Install once on a newly created engine, before its first connection."""

    from framework.database.connection import (  # noqa: PLC0415  # LAYER-1: database.connection composes PostgreSQLDatabase, which imports this module
        get_current_tenant,
    )

    pool_id = uuid4().hex
    tenant = get_current_tenant()
    tags: dict[str, str | int | float | bool | None] = {"db.pool.id": pool_id}
    if tenant is not None:
        tags["db.pool.tenant_scope_hash"] = hashlib.blake2b(tenant.encode(), digest_size=16).hexdigest()
    tags.update({f"db.pool.{key}": value for key, value in (pool_settings or {}).items()})

    def trace_event(action: str, record: Any, *, borrowed: bool = False) -> None:
        socket_tags = (
            record.record_info.get(_BORROW_TAGS, {})
            if borrowed
            else {
                "db.connection.id": record.info.get(_SOCKET_ID),
                "db.connection.uses": record.info.get(_USES, 0),
            }
        )
        observed = {**tags, **socket_tags, "db.pool.observation": action}
        opened_at = record.info.get(_OPENED_AT)
        if opened_at is not None:
            observed["db.connection.age_seconds"] = time.perf_counter() - opened_at
        # Event spans correlate lifecycle observations; their duration is not
        # acquisition latency or pure pool queue time.
        with start_span("database.pool.lifecycle", resource=action, tags=observed):
            pass

    @event.listens_for(engine, "do_connect")
    def on_attempt(_dialect: Any, record: Any, _args: Any, _kwargs: Any) -> None:
        record.info[_CONNECT_STARTED] = time.perf_counter()
        safe_increment("database.connection.attempt", include_tenant=False)

    @event.listens_for(engine, "connect")
    def on_connect(_connection: Any, record: Any) -> None:
        started = record.info.pop(_CONNECT_STARTED, None)
        record.info.update({_SOCKET_ID: uuid4().hex, _OPENED_AT: time.perf_counter(), _USES: 0})
        safe_increment("database.connection.opened", include_tenant=False)
        if started is not None:
            safe_histogram("database.connection.open_seconds", time.perf_counter() - started, include_tenant=False)
        trace_event("opened", record)

    @event.listens_for(engine, "close")
    def on_close(_connection: Any, record: Any) -> None:
        safe_increment("database.connection.closed", include_tenant=False)
        trace_event("closed", record)

    @event.listens_for(engine, "invalidate")
    def on_invalidate(_connection: Any, record: Any, _exception: Any) -> None:
        safe_increment("database.connection.invalidated", include_tenant=False)
        trace_event("invalidated", record)

    @event.listens_for(engine, "checkout")
    def on_checkout(_connection: Any, record: Any, _proxy: Any) -> None:
        record.record_info[_CHECKOUT_STARTED] = time.perf_counter()
        record.record_info[_BORROW_TAGS] = {
            "db.connection.id": record.info.get(_SOCKET_ID),
            "db.connection.reused": record.info.get(_USES, 0) > 0,
        }
        record.info[_USES] = record.info.get(_USES, 0) + 1
        safe_increment("database.pool.checkout", include_tenant=False)
        trace_event("checkout", record, borrowed=True)

    @event.listens_for(engine, "checkin")
    def on_checkin(_connection: Any, record: Any) -> None:
        started = record.record_info.pop(_CHECKOUT_STARTED, None)
        safe_increment("database.pool.checkin", include_tenant=False)
        trace_event("checkin", record, borrowed=True)
        record.record_info.pop(_BORROW_TAGS, None)
        if started is not None:
            safe_histogram("database.pool.connection_hold_seconds", time.perf_counter() - started, include_tenant=False)

    return pool_id
