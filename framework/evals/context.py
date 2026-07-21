"""Request-scoped eval fixture state and business-egress guard."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator

from framework.exceptions import ToolError

_active_fixture_set: ContextVar[str | None] = ContextVar("active_eval_fixture_set", default=None)
_active_live_external_tool: ContextVar[str | None] = ContextVar("active_eval_live_external_tool", default=None)


def active_fixture_set() -> str | None:
    return _active_fixture_set.get()


def active_live_external_tool() -> str | None:
    return _active_live_external_tool.get()


@contextmanager
def fixture_scope(fixture_set: str | None) -> Iterator[None]:
    token = _active_fixture_set.set(fixture_set)
    try:
        yield
    finally:
        _active_fixture_set.reset(token)


@contextmanager
def live_external_tool_scope(tool_name: str) -> Iterator[None]:
    token = _active_live_external_tool.set(tool_name)
    try:
        yield
    finally:
        _active_live_external_tool.reset(token)


def guard_business_egress(*, boundary: str, operation: str | None = None) -> None:
    fixture_set = active_fixture_set()
    if fixture_set is None:
        return
    raise ToolError(
        message="Live business-system network access is disabled during fixture-backed evaluation.",
        tool_name=boundary,
        details={"fixture_set": fixture_set, "operation": operation},
        is_retryable=False,
        error_type="EVAL_FIXTURE_EGRESS_BLOCKED",
    )


__all__ = [
    "active_fixture_set",
    "active_live_external_tool",
    "fixture_scope",
    "guard_business_egress",
    "live_external_tool_scope",
]
