"""Resolve registered budget templates independently of writes."""

from __future__ import annotations

from decimal import Decimal

from agentflow_core.budget.contributions import get_budget_policy_template_default
from agentflow_core.budget.policy import BudgetPolicyDocument
from agentflow_core.config.settings import (
    LLM_BUDGET_PER_TENANT,
    LLM_BUDGET_PER_USER,
    LLM_BUDGET_PER_USER_ENABLED_DEFAULT,
)


def registered_budget_policy_default(policy_id: str) -> BudgetPolicyDocument:
    """Resolve a core or extension template without customer-specific logic."""

    registered = get_budget_policy_template_default(policy_id)
    if registered is not None:
        return registered
    if policy_id != "default":
        raise ValueError(f"Budget policy template {policy_id!r} is not registered")
    return BudgetPolicyDocument(
        # Decimal(str(float)) is the value pydantic's float-to-Decimal validation produced from the float.
        monthly_cap_usd=Decimal(str(LLM_BUDGET_PER_TENANT)),
        user_budget_enabled=LLM_BUDGET_PER_USER_ENABLED_DEFAULT,
        user_monthly_cap_usd=(Decimal(str(LLM_BUDGET_PER_USER)) if LLM_BUDGET_PER_USER_ENABLED_DEFAULT else None),
    )
