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

from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal

PrincipalType = Literal["human", "service", "system"]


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


__all__ = [
    "LLMUsageContext",
    "PrincipalType",
    "request_principal_type",
    "request_user_id",
]
