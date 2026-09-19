"""Request-scoped eval environment state and business-egress guard."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator

from framework.exceptions import ToolError

_active_eval_environment: ContextVar[str | None] = ContextVar("active_eval_environment", default=None)
_active_prompt_eval_environment: ContextVar[str | None] = ContextVar("active_prompt_eval_environment", default=None)
_active_live_external_tool: ContextVar[str | None] = ContextVar("active_eval_live_external_tool", default=None)
_active_eval_guardrails_enabled: ContextVar[bool | None] = ContextVar("active_eval_guardrails_enabled", default=None)
_bypass_integration_gating_for_eval_environment: ContextVar[bool] = ContextVar(
    "bypass_integration_gating_for_eval_environment",
    default=False,
)


def active_eval_environment() -> str | None:
    return _active_eval_environment.get()


def active_prompt_eval_environment() -> str | None:
    """Eval environment whose discovery catalogs should be rendered into the prompt."""
    return _active_prompt_eval_environment.get()


def active_live_external_tool() -> str | None:
    return _active_live_external_tool.get()


def eval_guardrails_enabled() -> bool | None:
    """Return eval guardrail enablement when an eval environment is active."""
    return _active_eval_guardrails_enabled.get()


def bypass_integration_gating_for_eval_environment() -> bool:
    return _bypass_integration_gating_for_eval_environment.get()


@contextmanager
def eval_environment_tool_catalog_scope(eval_environment: str | None) -> Iterator[None]:
    """Bypass integration gating only while resolving an eval environment tool catalog."""
    if eval_environment is None:
        yield
        return
    token = _bypass_integration_gating_for_eval_environment.set(True)
    try:
        yield
    finally:
        _bypass_integration_gating_for_eval_environment.reset(token)


@contextmanager
def eval_guardrails_scope(enabled: bool | None) -> Iterator[None]:
    """Bind per-scenario eval guardrail enablement for the current request."""
    token = _active_eval_guardrails_enabled.set(enabled)
    try:
        yield
    finally:
        _active_eval_guardrails_enabled.reset(token)


@contextmanager
def eval_environment_scope(eval_environment: str | None) -> Iterator[None]:
    token = _active_eval_environment.set(eval_environment)
    try:
        yield
    finally:
        _active_eval_environment.reset(token)


@contextmanager
def eval_environment_prompt_catalog_scope(eval_environment: str | None) -> Iterator[None]:
    """Bind eval-environment discovery without enabling the business-egress guard."""
    token = _active_prompt_eval_environment.set(eval_environment)
    try:
        yield
    finally:
        _active_prompt_eval_environment.reset(token)


@contextmanager
def optional_eval_environment_scope(eval_environment: str | None) -> Iterator[None]:
    """Enter ``eval_environment_scope`` when ``eval_environment`` is set; otherwise no-op."""
    if eval_environment is None:
        yield
        return
    with eval_environment_scope(eval_environment):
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
    eval_environment = active_eval_environment()
    if eval_environment is None:
        return
    raise ToolError(
        message="Live business-system network access is disabled during eval-environment evaluation.",
        tool_name=boundary,
        details={"eval_environment": eval_environment, "operation": operation},
        is_retryable=False,
        error_type="EVAL_ENVIRONMENT_EGRESS_BLOCKED",
    )


__all__ = [
    "active_eval_environment",
    "active_prompt_eval_environment",
    "active_live_external_tool",
    "bypass_integration_gating_for_eval_environment",
    "eval_guardrails_enabled",
    "eval_guardrails_scope",
    "eval_environment_tool_catalog_scope",
    "eval_environment_prompt_catalog_scope",
    "eval_environment_scope",
    "guard_business_egress",
    "live_external_tool_scope",
    "optional_eval_environment_scope",
    "reset_live_external_tool_scope",
    "set_live_external_tool_scope",
]
