"""Resolve metered model usage against the trusted budget and authenticated requester."""

from __future__ import annotations

from dataclasses import dataclass, field

from agentflow_core.context.tool_context import get_auth_principal
from agentflow_core.plugins.budget_context import BudgetContext, get_current_budget_context
from agentflow_core.utils.principal_ref import PrincipalKind, parse_canonical_principal_id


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
