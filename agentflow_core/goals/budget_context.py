"""Durable budget attribution for unattended goal turns."""

from __future__ import annotations

from typing import Any

from agentflow_core.goals.models import GOAL_BUDGET_CONTEXT_METADATA_KEY
from agentflow_core.plugins.budget_context import BudgetContext


def goal_budget_context_payload(context: BudgetContext) -> dict[str, Any]:
    """Serialize one trusted immutable context into goal-owned metadata."""

    return context.model_dump(mode="json", by_alias=True, exclude_none=True)


def goal_budget_context_from_metadata(metadata: dict[str, Any]) -> BudgetContext | None:
    """Parse a persisted context while rejecting malformed snapshots."""

    raw_context = metadata.get(GOAL_BUDGET_CONTEXT_METADATA_KEY)
    if raw_context is None:
        return None
    return BudgetContext.model_validate(raw_context)


__all__ = [
    "GOAL_BUDGET_CONTEXT_METADATA_KEY",
    "goal_budget_context_from_metadata",
    "goal_budget_context_payload",
]
