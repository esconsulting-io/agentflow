"""Built-in budget behavior for tenant-only AgentFlow installations."""

from __future__ import annotations

from agentflow_core.plugins.budget_context import BudgetContext, BudgetSubject
from agentflow_core.plugins.registry import DEFAULT_PROVIDER_ID


def tenant_budget_context(tenant_name: str) -> BudgetContext:
    """Return the canonical shared-tenant subject used by default AgentFlow."""
    # Keyword names are the models' field aliases: the names their constructors are typed with.

    tenant_subject = BudgetSubject(
        provider=DEFAULT_PROVIDER_ID,
        subjectType="tenant",
        subjectId=tenant_name,
        displayName=tenant_name,
    )
    return BudgetContext(
        provider=DEFAULT_PROVIDER_ID,
        funderSubject=tenant_subject,
        attributionSubject=tenant_subject,
    )


__all__ = ["tenant_budget_context"]
