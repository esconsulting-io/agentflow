"""Request-scoped principal attribution for the LLM usage-tracking pipeline.

Usage normally follows the immutable authenticated principal. Workspace-funded
Slack turns explicitly capture their bot payer in BudgetContext; the requester
remains the authenticated principal and actor for permissions and auditing.

Defaults
--------

Without an authenticated principal, usage resolves to the explicit background
state: no user ID and principal kind ``system``.

This is the shape of any code path that runs outside a request — a
background job, an eval harness, a worker cron. LLM calls from those
paths still get a row in ``llm_usage_events``; they're just stamped as
``principal_type="system"`` with no user attribution.

Population
----------

Populated inside the Auth0 auth flow (``app.middleware.auth0_middleware``)
at the same point the tenant contextvar is set. Starlette isolates
ContextVars per request-task automatically, so the values set during
dependency resolution are visible for the entire request (including any
``fire_and_forget`` continuations the endpoint spawns) and are scrubbed
on task teardown without manual reset.

Principal kind
--------------

Usage rows record the canonical ``PrincipalKind`` (``"human"`` | ``"service"`` |
``"system"``) of the payer or authenticated principal; no auth resolves to ``"system"``.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Iterator

from config.agent_identity import MAIN_AGENT_NAME
from framework.budget.context import BudgetContext, get_current_budget_context
from framework.context.tool_context import (
    get_agent_id,
    get_agent_name,
    get_auth_principal,
    set_agent_id,
    set_agent_name,
)
from framework.identity.principal import PrincipalKind, parse_canonical_principal_id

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


def _trusted_runtime_budget_context() -> BudgetContext | None:
    ambient = get_current_budget_context()
    if ambient is not None:
        return ambient
    principal = get_auth_principal()
    candidate = principal.runtime_budget_context if principal is not None else None
    return candidate if isinstance(candidate, BudgetContext) else None


@dataclass(frozen=True)
class LLMUsageContext:
    """Lightweight ``context`` object for LLM calls made outside an Agent.run turn.

    ``record_llm_usage_event`` resolves attribution by reading attributes off
    the call's ``context`` argument (``agent_id``, ``agent_name``,
    ``conversation_id``, ``call_id``) before falling back to the request-scoped
    contextvars. Call sites that are not driven by an ``ExecutionContext`` —
    utility endpoints, conversation title generation, background compaction —
    pass this object so their usage rows land attributed instead of as
    "Unattributed" on the cost dashboard.
    """

    agent_id: str | None = None
    agent_name: str | None = None
    conversation_id: str | None = None
    call_id: str | None = None
    parent_call_id: str | None = None
    root_call_id: str | None = None
    budget_context: BudgetContext | None = field(default_factory=_trusted_runtime_budget_context)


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


def get_usage_principal_id(*, budget_context: BudgetContext | None = None) -> str | None:
    """Return the captured payer, keeping the authenticated requester separate."""
    context = budget_context if budget_context is not None else _trusted_runtime_budget_context()
    if context is not None and context.charged_principal_id is not None:
        return context.charged_principal_id
    principal = get_auth_principal()
    if principal is None or principal.principal_kind == "system":
        return None
    return principal.user_id


def get_usage_principal_type(*, budget_context: BudgetContext | None = None) -> PrincipalKind:
    """Return usage vocabulary directly from the canonical principal kind."""
    context = budget_context if budget_context is not None else _trusted_runtime_budget_context()
    if context is not None and context.charged_principal_id is not None:
        return parse_canonical_principal_id(context.charged_principal_id).kind
    principal = get_auth_principal()
    return principal.principal_kind if principal is not None else "system"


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
    "LLMUsageContext",
    "LEGACY_MAINTENANCE_USAGE_AGENT_NAME",
    "RESERVED_USAGE_AGENT_NAMES",
    "SYSTEM_USAGE_AGENT_NAME",
    "agent_usage_attribution",
    "main_agent_usage_attribution",
    "get_usage_principal_id",
    "get_usage_principal_type",
    "is_reserved_usage_agent_name",
    "system_usage_attribution",
]
