"""Agent attribution and nested tool metrics for model calls."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator

from agentflow_core.config.agent_identity import MAIN_AGENT_NAME
from agentflow_core.tenant_scope.context_values import validate_optional_context_value

# Reserved attribution name for platform/background LLM work that is not any
# agent's job (KB ingestion enrichment, vision captioning, brand autofill,
# tool-code generation, utility ``/llm/*`` calls without an ``agent_id``).
# Recorded name-only rows form a separate bucket; reporting never looks up a
# present-day agent by this name.
SYSTEM_USAGE_AGENT_NAME = "System"
# Historical rows emitted by the reverted maintenance workload still use this
# name. Keep it reserved until those rows can no longer appear in reporting.
LEGACY_MAINTENANCE_USAGE_AGENT_NAME = "Maintenance"
RESERVED_USAGE_AGENT_NAMES = frozenset({SYSTEM_USAGE_AGENT_NAME, LEGACY_MAINTENANCE_USAGE_AGENT_NAME})


def is_reserved_usage_agent_name(name: str) -> bool:
    """Return whether ``name`` collides with a current or historical platform bar."""
    lookup = name.lower()
    return any(lookup == reserved.lower() for reserved in RESERVED_USAGE_AGENT_NAMES)


current_agent_id: ContextVar[str | None] = ContextVar("current_agent_id", default=None)
current_agent_name: ContextVar[str | None] = ContextVar("current_agent_name", default=None)


def set_agent_id(agent_id: str | None) -> None:
    """Set the executing agent's id, which scopes agent-assigned resources such as knowledge bases."""
    current_agent_id.set(validate_optional_context_value(agent_id, "agent_id"))


def get_agent_id() -> str | None:
    """Return the executing agent's id, or ``None`` outside an agent run."""
    return current_agent_id.get()


def set_agent_name(agent_name: str | None) -> None:
    """Set the executing agent's name (for example ``MainAgent``).

    The LLM-usage recorder reads it to attribute cost rows to a specific agent or sub-agent. An agent's ``run``
    sets it when it enters its turn loop, and a sub-agent's return restores the parent's value.
    """
    current_agent_name.set(validate_optional_context_value(agent_name, "agent_name"))


def get_agent_name() -> str | None:
    """Return the agent name currently bound to the execution context."""
    return current_agent_name.get()


_tool_call_metrics: ContextVar[Any | None] = ContextVar("tool_call_metrics", default=None)


@contextmanager
def tool_call_metrics_scope(execution_context: Any) -> Iterator[None]:
    """Bind a running tool call's execution context as the metrics target for the LLM calls it makes."""
    token = _tool_call_metrics.set(execution_context)
    try:
        yield
    finally:
        _tool_call_metrics.reset(token)


def llm_metrics_context(context: Any) -> Any | None:
    """The execution context one LLM call's token, cost and model metrics accumulate into.

    An execution context accumulates its own calls. A usage context that carries the call id of the tool call
    bound by :func:`tool_call_metrics_scope` accumulates into that tool call, so the call's END event reports
    the models it ran. Any other context accumulates nowhere.
    """
    if hasattr(context, "add_llm_metrics"):
        return context
    tool_call = _tool_call_metrics.get()
    if tool_call is not None and context is not None and getattr(context, "call_id", None) == tool_call.call_id:
        return tool_call
    return None


@contextmanager
def _agent_attribution(*, agent_name: str) -> Iterator[None]:
    """Bind the usage-attribution contextvars to ``agent_name`` for the block.

    Clears ``agent_id`` and stamps ``agent_name`` so every LLM call inside the
    block — including ``asyncio.gather`` fan-outs, which copy the context at
    task-creation time — retains that recorded name in a separate usage bucket.
    It does not resolve a present-day agent by name. Restores both contextvars on exit so
    the binding never leaks past the off-turn entry point.
    """
    prev_agent_id = get_agent_id()
    prev_agent_name = get_agent_name()
    set_agent_id(None)
    set_agent_name(agent_name)
    try:
        yield
    finally:
        set_agent_id(prev_agent_id)
        set_agent_name(prev_agent_name)


@contextmanager
def main_agent_usage_attribution() -> Iterator[None]:
    """Attribute LLM usage in the block to ``MainAgent``.

    Used by Wiki curation and user-scope sleep-time memory. Without a captured
    ID, this remains a historical name bucket, not a claim about today's agent.
    An explicit ``context.agent_id`` takes precedence;
    otherwise usage recording falls back to this contextvar-bound name.
    """
    with _agent_attribution(agent_name=MAIN_AGENT_NAME):
        yield


@contextmanager
def agent_usage_attribution(*, agent_id: str) -> Iterator[None]:
    """Bind off-turn work to the agent whose resources it is maintaining."""
    prev_agent_id = get_agent_id()
    prev_agent_name = get_agent_name()
    set_agent_id(agent_id)
    set_agent_name(None)
    try:
        yield
    finally:
        set_agent_id(prev_agent_id)
        set_agent_name(prev_agent_name)


@contextmanager
def system_usage_attribution() -> Iterator[None]:
    """Attribute LLM usage in the block to the reserved ``System`` bucket.

    For platform/background LLM work that is not any agent's job, so the rows
    form a distinct "System" bar in the by-agent rollup.

    Boundary: this CM is NOT the canonical way to land a direct call in the
    System bucket. A single LLM call should pass an inline
    ``context=LLMUsageContext(agent_name=SYSTEM_USAGE_AGENT_NAME)`` instead.
    This CM exists ONLY for fan-out blocks whose inner LLM calls pass no
    ``context=`` (e.g. the contextual-processor per-chunk gather), where the
    contextvar binding is the only attribution channel. Do not add a third path.

    An explicit ``context.agent_id`` takes precedence; otherwise usage
    recording falls back to this contextvar-bound name.
    """
    with _agent_attribution(agent_name=SYSTEM_USAGE_AGENT_NAME):
        yield


__all__ = [
    "get_agent_id",
    "get_agent_name",
    "set_agent_id",
    "set_agent_name",
    "LEGACY_MAINTENANCE_USAGE_AGENT_NAME",
    "RESERVED_USAGE_AGENT_NAMES",
    "SYSTEM_USAGE_AGENT_NAME",
    "agent_usage_attribution",
    "main_agent_usage_attribution",
    "is_reserved_usage_agent_name",
    "system_usage_attribution",
]
