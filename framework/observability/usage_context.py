"""Request-scoped principal attribution for the LLM usage-tracking pipeline.

These ContextVars carry ``(user_id, principal_type)`` from request-time auth
resolution down to the LiteLLM writer (landed in PR 3) so that every row we
insert into ``llm_usage_events`` can be attributed to the caller that
triggered it.

Defaults
--------

Both vars default to the "uncontextualized background task" state:

- ``request_user_id = None``
- ``request_principal_type = "system"``

This is the shape of any code path that runs outside a request — a
scheduled wakeup, an eval harness, a worker cron. LLM calls from those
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

The ``Auth0User.principal_type`` literal (``"user"`` | ``"machine"``) is
auth-layer vocabulary. We translate to billing-layer vocabulary here:

- ``Auth0User.principal_type == "user"``   → ``"human"``
- ``Auth0User.principal_type == "machine"`` → ``"service"``
- no auth (default)                         → ``"system"``
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Iterator, Literal

from config.settings import MAIN_AGENT_NAME
from framework.context.tool_context import (
    get_agent_id,
    get_agent_name,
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


# Set by auth dependency resolution post-verification; read by the writer
# (PR 3) when enqueueing an ``llm_usage_events`` row.
request_user_id: ContextVar[str | None] = ContextVar("request_user_id", default=None)
request_principal_type: ContextVar[PrincipalType] = ContextVar("request_principal_type", default="system")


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

    For off-turn entry points that do a specific agent's work (scheduled
    account-research/recommendation refreshes, the on-demand recommendation
    endpoint, Wiki curation) so their rows merge into the MainAgent bar.

    The name binding only takes effect when the inner LLM call carries no
    ``conversation_id`` whose conversation has an agent: the by-agent rollup
    resolves ``conversation.agent_id`` first and only falls back to this
    contextvar-bound name otherwise. That holds in practice for these off-turn
    sites, which run without a turn-bound conversation.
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

    The name binding only takes effect when the inner LLM call carries no
    ``conversation_id`` whose conversation has an agent (the rollup resolves
    ``conversation.agent_id`` first) — true for these off-turn platform sites.
    """
    with _agent_attribution(agent_name=SYSTEM_USAGE_AGENT_NAME):
        yield


__all__ = [
    "LLMUsageContext",
    "PrincipalType",
    "SYSTEM_USAGE_AGENT_NAME",
    "main_agent_usage_attribution",
    "request_principal_type",
    "request_user_id",
    "system_usage_attribution",
]
