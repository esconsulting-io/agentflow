"""Capture and restore the trusted budget context of queued runtime work."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from agentflow_core.context import tool_context
from agentflow_core.plugins.budget_context import BudgetContext


def capture_current_runtime_budget_context_payload() -> dict[str, Any]:
    """Return the authenticated request's funding context for durable work."""

    principal = tool_context.get_auth_principal()
    context = principal.runtime_budget_context if principal is not None else None
    if not isinstance(context, BudgetContext):
        raise ValueError("Queued runtime work requires the caller's trusted budget context")
    return context.model_dump(mode="json", by_alias=True)


def require_runtime_budget_context(payload: Mapping[str, Any], *, owner: str) -> BudgetContext:
    """Validate the budget snapshot persisted when queued work was admitted."""
    if "budget_context" not in payload:
        raise ValueError(f"{owner} is missing budget_context; legacy queued work cannot run safely")
    try:
        return BudgetContext.model_validate(payload["budget_context"])
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{owner} has no valid trusted budget_context") from exc
