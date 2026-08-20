"""Built-in budget behavior for tenant-only AgentFlow installations."""

from __future__ import annotations

from framework.budget.context import BudgetContext, BudgetSubject
from framework.plugins.registry import DEFAULT_PROVIDER_ID


def tenant_budget_context(tenant_name: str) -> BudgetContext:
    """Return the canonical shared-tenant subject used by default AgentFlow."""

    return BudgetContext(
        provider=DEFAULT_PROVIDER_ID,
        primary_subject=BudgetSubject(
            provider=DEFAULT_PROVIDER_ID,
            subject_type="tenant",
            subject_id=tenant_name,
            display_name=tenant_name,
        ),
    )


__all__ = ["tenant_budget_context"]
