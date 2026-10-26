"""Request-scoped eval fixture state and business-egress guard."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator

from framework.exceptions import ToolError

_active_fixture_set: ContextVar[str | None] = ContextVar("active_eval_fixture_set", default=None)
_active_prompt_fixture_set: ContextVar[str | None] = ContextVar("active_eval_prompt_fixture_set", default=None)
_active_live_external_tool: ContextVar[str | None] = ContextVar("active_eval_live_external_tool", default=None)
_active_eval_guardrails_enabled: ContextVar[bool | None] = ContextVar("active_eval_guardrails_enabled", default=None)
_bypass_integration_gating_for_fixture_eval: ContextVar[bool] = ContextVar(
    "bypass_integration_gating_for_fixture_eval",
    default=False,
)


def active_fixture_set() -> str | None:
    return _active_fixture_set.get()


def active_prompt_fixture_set() -> str | None:
    """Fixture world whose discovery catalogs should be rendered into the prompt."""
    return _active_prompt_fixture_set.get()


def active_live_external_tool() -> str | None:
    return _active_live_external_tool.get()


def eval_guardrails_enabled() -> bool | None:
    """Return eval guardrail enablement when a fixture-backed eval request is active."""
    return _active_eval_guardrails_enabled.get()


def bypass_integration_gating_for_fixture_eval() -> bool:
    return _bypass_integration_gating_for_fixture_eval.get()


@contextmanager
def fixture_eval_tool_catalog_scope(_fixture_set: str | None) -> Iterator[None]:
    """Bypass integration gating only while resolving an agent tool catalog for fixture eval."""
    if _fixture_set is None:
        yield
        return
    token = _bypass_integration_gating_for_fixture_eval.set(True)
    try:
        yield
    finally:
        _bypass_integration_gating_for_fixture_eval.reset(token)


@contextmanager
def eval_guardrails_scope(enabled: bool | None) -> Iterator[None]:
    """Bind per-scenario eval guardrail enablement for the current request."""
    token = _active_eval_guardrails_enabled.set(enabled)
    try:
        yield
    finally:
        _active_eval_guardrails_enabled.reset(token)


@contextmanager
def fixture_scope(fixture_set: str | None) -> Iterator[None]:
    token = _active_fixture_set.set(fixture_set)
    try:
        yield
    finally:
        _active_fixture_set.reset(token)


@contextmanager
def fixture_prompt_catalog_scope(fixture_set: str | None) -> Iterator[None]:
    """Bind fixture-backed discovery without enabling the business-egress guard."""
    token = _active_prompt_fixture_set.set(fixture_set)
    try:
        yield
    finally:
        _active_prompt_fixture_set.reset(token)


@contextmanager
def optional_fixture_scope(fixture_set: str | None) -> Iterator[None]:
    """Enter ``fixture_scope`` when ``fixture_set`` is set; otherwise no-op."""
    if fixture_set is None:
        yield
        return
    with fixture_scope(fixture_set):
        yield


@contextmanager
def live_external_tool_scope(tool_name: str) -> Iterator[None]:
    token = _active_live_external_tool.set(tool_name)
    try:
        yield
    finally:
        _active_live_external_tool.reset(token)


def set_live_external_tool_scope(tool_name: str):
    """Enter live-external scope in the current task; return token for ``reset_live_external_tool_scope``."""
    return _active_live_external_tool.set(tool_name)


def reset_live_external_tool_scope(token) -> None:
    """Exit live-external scope using the token from ``set_live_external_tool_scope``."""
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
    "active_prompt_fixture_set",
    "active_live_external_tool",
    "bypass_integration_gating_for_fixture_eval",
    "eval_guardrails_enabled",
    "eval_guardrails_scope",
    "fixture_eval_tool_catalog_scope",
    "fixture_prompt_catalog_scope",
    "fixture_scope",
    "guard_business_egress",
    "live_external_tool_scope",
    "optional_fixture_scope",
    "reset_live_external_tool_scope",
    "set_live_external_tool_scope",
]
