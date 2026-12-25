"""Runtime detector for nested tenant-session leases (rulebook QRY-2).

Tenant admission is a non-reentrant per-tenant semaphore. A task that already holds a lease and asks for a second
one on the same tenant waits on permits that other such holders keep, so under load they all time out together as
503s. ``TenantDatabaseRegistry.session()`` calls :func:`enter_lease` for every lease. A second lease taken by the
same task on the same tenant is reported:

- ``warn`` (the default, production): the ``database.admission.nested`` metric plus one warning per call site.
- ``raise``: :class:`NestedLeaseError` at the site.
- ``record`` (pytest): like ``warn`` without the log line; :func:`recorded_sites` returns what was seen. The autouse
  ``_no_new_nested_leases`` fixture in ``tests/conftest.py`` fails a test that takes a nested lease, unless the
  holder lives in ``tests/`` or is listed in ``verification/nested_lease_baseline.txt`` (the shrink-only list of
  holders that already nested when this detector landed).

A reviewed nested site that cannot be restructured yet runs inside :func:`allow_nested_lease` with a reason, which
is the allowlist: ``grep -rn allow_nested_lease`` lists every exception.

Leases are tracked per task, not per context: ``create_task`` copies the context, and a child task's lease is its
own, not a nested one.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Iterator
import contextlib
from contextvars import ContextVar
from dataclasses import dataclass
import re
import sys
from types import CodeType
from typing import Literal

from agentflow_core.core_paths import REPO_ROOT
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.metrics import safe_increment

logger = get_logger()

NestedLeasePolicy = Literal["warn", "raise", "record"]

# Where a lease was opened: the first frame outside the session machinery, as (code object, line).
LeaseOrigin = tuple[CodeType, int] | None
# (task id, tenant, origin) for each lease this context's tasks hold. A tuple, so each ``set`` makes a new value and
# a child context never sees a parent's later changes.
_held: ContextVar[tuple[tuple[int, str, LeaseOrigin], ...]] = ContextVar("tenant_session_leases", default=())
_allowed: ContextVar[str | None] = ContextVar("nested_lease_allowed_reason", default=None)

_MAX_SITES = 256


class _NestedLeaseMonitor:
    """The process policy and the call sites seen taking a nested lease (at most ``_MAX_SITES``)."""

    __slots__ = ("policy", "sites")

    def __init__(self) -> None:
        self.policy: NestedLeasePolicy = "warn"
        self.sites: Counter[str] = Counter()


_monitor = _NestedLeaseMonitor()
_REPO_ROOT = REPO_ROOT.as_posix() + "/"
_IGNORED_FRAME_FILES = (
    "/agentflow_core/database/nested_leases.py",
    "/agentflow_core/database/tenant_registry.py",
    "/agentflow_core/database/connection.py",
    "/agentflow_core/utils/db_session.py",
    "/contextlib.py",
    "/sqlalchemy/",
)


class NestedLeaseError(RuntimeError):
    """A task asked for a second session on a tenant while it still held one (QRY-2)."""


@dataclass(frozen=True, slots=True)
class LeaseToken:
    previous: tuple[tuple[int, str, LeaseOrigin], ...]
    origin: LeaseOrigin = None
    nested: bool = False


_POLICIES: tuple[NestedLeasePolicy, ...] = ("warn", "raise", "record")


def set_nested_lease_policy(policy: str) -> NestedLeasePolicy:
    """Set the process policy and return the previous one. Tests use ``raise``; production keeps ``warn``."""
    if policy not in _POLICIES:
        raise ValueError(f"Unknown nested-lease policy {policy!r}; expected one of {_POLICIES}")
    previous = _monitor.policy
    _monitor.policy = next(item for item in _POLICIES if item == policy)
    return previous


def recorded_sites() -> dict[str, int]:
    """Call sites that took a nested lease, with counts, since the last :func:`reset_recorded_sites`."""
    return dict(_monitor.sites)


def reset_recorded_sites() -> None:
    _monitor.sites.clear()


_LINE = re.compile(r":\d+ in ")


def site_key(site: str) -> str:
    """A recorded site without its line numbers, so a baseline entry survives edits elsewhere in the file."""
    return _LINE.sub(" in ", site)


@contextlib.contextmanager
def allow_nested_lease(reason: str) -> Iterator[None]:
    """Allow a reviewed nested lease inside this block. ``reason`` names why it cannot share the outer session."""
    if not reason.strip():
        raise ValueError("allow_nested_lease needs a reason")
    token = _allowed.set(reason)
    try:
        yield
    finally:
        _allowed.reset(token)


def _task_key() -> int:
    task = asyncio.current_task()
    return id(task) if task is not None else 0


def _origin() -> LeaseOrigin:
    """The first frame outside the session machinery. Cheap: no string is built until a report needs one."""
    frame = sys._getframe(2)
    while frame is not None:
        if not any(part in frame.f_code.co_filename.replace("\\", "/") for part in _IGNORED_FRAME_FILES):
            return frame.f_code, frame.f_lineno
        frame = frame.f_back
    return None


def describe_origin(origin: LeaseOrigin) -> str:
    """``path:line in function``, relative to the repo."""
    if origin is None:
        return "<unknown>"
    code, line = origin
    return f"{code.co_filename.replace(chr(92), '/').removeprefix(_REPO_ROOT)}:{line} in {code.co_name}"


def enter_lease(tenant_name: str) -> LeaseToken:
    """Record a lease for the current task, reporting it first if the task already holds one on ``tenant_name``."""
    held = _held.get()
    task = _task_key()
    origin = _origin()
    outer = next((lease for lease in held if lease[0] == task and lease[1] == tenant_name), None)
    if outer is not None:
        _report_nested(tenant_name, inner=origin, outer=outer[2])
    _held.set((*held, (task, tenant_name, origin)))
    return LeaseToken(previous=held, origin=origin, nested=outer is not None)


def exit_lease(token: LeaseToken) -> None:
    # The lease ends where it began, so restore the exact tuple seen on entry rather than removing one element:
    # a context manager exits in LIFO order within its task.
    _held.set(token.previous)


def _report_nested(tenant_name: str, *, inner: LeaseOrigin, outer: LeaseOrigin) -> None:
    reason = _allowed.get()
    safe_increment(
        "database.admission.nested",
        tags=[f"allowed:{'true' if reason else 'false'}"],
        include_tenant=False,
    )
    if reason:
        return
    site = f"{describe_origin(inner)} <- held by {describe_origin(outer)}"
    first_time = site not in _monitor.sites
    if first_time and len(_monitor.sites) >= _MAX_SITES:
        site = "<other>"
    _monitor.sites[site] += 1
    if _monitor.policy == "raise":
        raise NestedLeaseError(
            f"Nested tenant session at {site}: this task already holds a session on tenant {tenant_name!r}. "
            "Pass the open session down (QRY-2) or, for a reviewed exception, wrap the call in "
            "allow_nested_lease(reason)."
        )
    if _monitor.policy == "warn" and first_time:
        logger.warning(
            "Task opened a second session on a tenant it already holds a session for",
            event="database.admission.nested",
            data={"call_site": site},
        )
