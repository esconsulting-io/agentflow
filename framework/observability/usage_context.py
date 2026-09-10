"""Request-scoped principal attribution for the LLM usage-tracking pipeline.

Usage attribution reads the same immutable authenticated-principal ContextVar
used by ownership and tools. There is no second ambient ID/type pair that can
drift from authentication.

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

Principal-type mapping
----------------------

The ``AuthenticatedPrincipal.principal_type`` literal (``"user"`` | ``"machine"``) is
auth-layer vocabulary. We translate to billing-layer vocabulary here:

- ``AuthenticatedPrincipal.principal_type == "user"``   → ``"human"``
- ``AuthenticatedPrincipal.principal_type == "machine"`` → ``"service"``
- no auth (default)                         → ``"system"``
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Iterator, Literal

from config.settings import MAIN_AGENT_NAME
from framework.budget.context import BudgetContext, get_current_budget_context
from framework.context.tool_context import (
    get_agent_id,
    get_agent_name,
    get_auth_principal,
    set_agent_id,
    set_agent_name,
)

PrincipalType = Literal["human", "service", "system"]

# Reserved attribution name for platform/background LLM work that is not any
# agent's job (KB ingestion enrichment, vision captioning, brand autofill,
# tool-code generation, utility ``/llm/*`` calls without an ``agent_id``). No
# ``agents`` row is named "System", so the by-agent usage rollup groups these
# rows into their own "System" bar instead of "Unattributed".
SYSTEM_USAGE_AGENT_NAME = "System"

# Reserved attribution name for sleep-time conversation maintenance: the memory
# maintainer and the Wiki curator that review a transcript after it settles.
# This spend is recurring background work the tenant never asked for turn by
# turn, so it gets its own bar rather than merging into the bar of whichever
# agent the reviewed conversation belongs to. ES-289 could run unnoticed
# precisely because this workload was indistinguishable from agent chat spend.
MAINTENANCE_USAGE_AGENT_NAME = "Maintenance"

# Attribution names the platform owns. A tenant ``agents`` row carrying one of
# these would silently absorb platform spend into a tenant-visible agent bar
# (and, for maintenance, into the workload budget's own spend basis), so the
# agent catalog refuses them on create and rename.
RESERVED_USAGE_AGENT_NAMES = frozenset({SYSTEM_USAGE_AGENT_NAME, MAINTENANCE_USAGE_AGENT_NAME})


def is_reserved_usage_agent_name(name: str) -> bool:
    """Return whether ``name`` collides with a platform-owned attribution bar.

    Case-insensitive to match ``uq_agents_name_ci``, which is the uniqueness
    rule the by-agent rollup joins under.
    """
    return name.strip().lower() in {reserved.lower() for reserved in RESERVED_USAGE_AGENT_NAMES}


def _trusted_runtime_budget_context() -> BudgetContext | None:
    ambient = get_current_budget_context()
    if ambient is not None:
        return ambient
    principal = get_auth_principal()
    candidate = getattr(principal, "runtime_budget_context", None)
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


def get_usage_principal_id() -> str | None:
    """Return the authenticated principal key used by budgets and usage rows."""
    principal = get_auth_principal()
    if principal is None or principal.principal_kind == "system":
        return None
    return principal.user_id


def get_usage_principal_type() -> PrincipalType:
    """Return usage vocabulary directly from the canonical principal kind."""
    principal = get_auth_principal()
    return principal.principal_kind if principal is not None else "system"


@contextmanager
def _agent_attribution(*, agent_name: str) -> Iterator[None]:
    """Bind the usage-attribution contextvars to ``agent_name`` for the block.

    Clears ``agent_id`` and stamps ``agent_name`` so every LLM call inside the
    block — including ``asyncio.gather`` fan-outs, which copy the context at
    task-creation time — resolves to ``agent_name`` via the by-agent usage
    rollup's case-insensitive name join. Restores both contextvars on exit so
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

    For off-turn entry points that do MainAgent's own work, so their rows merge
    into the MainAgent bar. It has no in-repo callers: sleep-time memory review
    and Wiki curation were the last two and moved to
    :func:`maintenance_usage_attribution` in ES-294, because recurring
    background maintenance is not MainAgent's work and hid there. Do not reach
    for this to silence an "Unattributed" row — a row that is not a specific
    agent's work belongs in the System or Maintenance bucket.

    Precedence: the by-agent rollup resolves the usage row's own ``agent_id``
    first, then the agent whose name matches the row's ``agent_name``
    case-insensitively, then groups by that raw name. The reviewed
    conversation's agent is consulted only by the legacy ledger read in
    ``app/endpoints/usage.py``, and only for a row carrying neither an id nor a
    name; the canonical reporting projection in
    ``framework/billing/usage_summary.py`` drops ``conversation_id`` from its
    source entirely. So this binding wins over the conversation's agent, and it
    wins whether or not the inner call carries a ``conversation_id`` — the only
    thing that overrides it is an explicit ``agent_id`` on the call's context.
    """
    with _agent_attribution(agent_name=MAIN_AGENT_NAME):
        yield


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

    See :func:`main_agent_usage_attribution` for the rollup precedence this
    binding relies on. An explicit ``agent_id`` on the inner call's context is
    the only thing that overrides it.
    """
    with _agent_attribution(agent_name=SYSTEM_USAGE_AGENT_NAME):
        yield


@contextmanager
def maintenance_usage_attribution() -> Iterator[None]:
    """Attribute LLM usage in the block to the reserved ``Maintenance`` bucket.

    For sleep-time conversation maintenance — the memory maintainer and the
    Wiki curator — so their recurring background spend forms its own bar in the
    by-agent rollup instead of merging into ``MainAgent`` or into the bar of the
    agent that owns the reviewed conversation.

    Callers must not also pass an ``agent_id`` on the LLM call's usage context:
    an explicit id outranks this binding and would put the row back on that
    agent's bar. The conversation ID and claim token stay on the usage context
    for reconciliation; they do not affect which bar the row lands on.

    See :func:`main_agent_usage_attribution` for the rollup precedence.
    """
    with _agent_attribution(agent_name=MAINTENANCE_USAGE_AGENT_NAME):
        yield


__all__ = [
    "LLMUsageContext",
    "MAINTENANCE_USAGE_AGENT_NAME",
    "PrincipalType",
    "RESERVED_USAGE_AGENT_NAMES",
    "SYSTEM_USAGE_AGENT_NAME",
    "get_usage_principal_id",
    "get_usage_principal_type",
    "is_reserved_usage_agent_name",
    "main_agent_usage_attribution",
    "maintenance_usage_attribution",
    "system_usage_attribution",
]
