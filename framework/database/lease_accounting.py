"""Per-request tenant-lease accounting for the connection budget (rulebook CONN-1, roadmap C22).

Two signals, both emitted from ``TenantDatabaseRegistry.session()``:

- ``database.lease.acquired`` counts every lease, tagged with the subsystem that opened it (the package, or the
  module for ``framework/services`` and ``app/endpoints``), so a checkout budget can say which subsystem spent it.
- ``database.request.peak_leases`` records, once per request, the most leases the request held at the same time.
  Child tasks share their request's counter (``create_task`` copies the context, and the counter is one object), so
  concurrent fan-out is what this measures.

``request_lease_accounting()`` opens the per-request scope; the HTTP middleware wraps each request in it.
"""

from __future__ import annotations

from collections.abc import Iterator
import contextlib
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from framework.database.nested_leases import LeaseOrigin
from framework.observability.metrics import safe_histogram, safe_increment

_REPO_ROOT = Path(__file__).resolve().parents[2].as_posix() + "/"
# Packages too broad to attribute to as a whole: attribute to their modules instead.
_PER_MODULE = ("framework/services/", "app/endpoints/")


@dataclass(slots=True)
class RequestLeases:
    active: int = 0
    peak: int = 0
    total: int = 0


_request: ContextVar[RequestLeases | None] = ContextVar("request_tenant_leases", default=None)


def subsystem_of(origin: LeaseOrigin) -> str:
    """A bounded attribution label for the code that opened a lease: ``billing``, ``services.outbox_handlers``."""
    if origin is None:
        return "unknown"
    path = origin[0].co_filename.replace("\\", "/")
    if not path.startswith(_REPO_ROOT):
        return "external"
    relative = path.removeprefix(_REPO_ROOT).removesuffix(".py")
    for prefix in _PER_MODULE:
        if relative.startswith(prefix):
            parts = relative.removeprefix(prefix).split("/")
            return f"{prefix.rstrip('/').rsplit('/', 1)[-1]}.{parts[0]}"
    parts = relative.split("/")
    if parts[0] == "framework" and len(parts) > 2:
        return parts[1]
    return parts[0] if len(parts) > 1 else "root"


def lease_started(origin: LeaseOrigin) -> RequestLeases | None:
    safe_increment("database.lease.acquired", tags=[f"subsystem:{subsystem_of(origin)}"], include_tenant=False)
    leases = _request.get()
    if leases is not None:
        leases.active += 1
        leases.total += 1
        leases.peak = max(leases.peak, leases.active)
    return leases


def lease_ended(leases: RequestLeases | None) -> None:
    if leases is not None:
        leases.active -= 1


@contextlib.contextmanager
def request_lease_accounting() -> Iterator[RequestLeases]:
    """Count the tenant leases one request holds at once; record the peak when the request ends."""
    leases = RequestLeases()
    token = _request.set(leases)
    try:
        yield leases
    finally:
        _request.reset(token)
        if leases.total:
            safe_histogram("database.request.peak_leases", leases.peak, include_tenant=False)
