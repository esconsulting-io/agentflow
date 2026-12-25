"""Resolve a tenant-owned policy template with a trusted scoped allowance."""

from __future__ import annotations

from dataclasses import dataclass

from agentflow_core.budget.active_policy import ActiveBudgetPolicy
from agentflow_core.budget.policy import BudgetPolicyDocument
from agentflow_core.budget.policy_store import budget_policy_digest
from agentflow_core.plugins.budget_context import BudgetContext


@dataclass(frozen=True, slots=True)
class EffectiveBudgetPolicy:
    """The exact policy enforced for one immutable budget context."""

    policy_id: str
    template_version: int
    template_lock_version: int
    digest: str
    document: BudgetPolicyDocument
    source: dict[str, object]


def resolve_effective_budget_policy(
    *,
    budget_context: BudgetContext,
    active_template: ActiveBudgetPolicy,
) -> EffectiveBudgetPolicy:
    """Apply a provider-declared cap override without customer vocabulary in core."""

    if active_template.policy_id != budget_context.policy_template_id:
        raise ValueError("Active budget policy does not match the budget context template")
    document = active_template.document
    source: dict[str, object] = {
        "kind": "policy_template",
        "policy_id": active_template.policy_id,
        "version": active_template.version,
    }
    if budget_context.allowance_override_usd is not None:
        document = document.model_copy(update={"monthly_cap_usd": budget_context.allowance_override_usd})
        scope = budget_context.allowance_override_scope
        assert scope is not None
        source = {
            "kind": "scoped_override",
            "provider": scope.provider,
            "scope_type": scope.scope_type,
            "scope_id": scope.scope_id,
            "source_version": budget_context.allowance_source_version,
            "fallback_policy_id": active_template.policy_id,
            "fallback_policy_version": active_template.version,
        }
    return EffectiveBudgetPolicy(
        policy_id=active_template.policy_id,
        template_version=active_template.version,
        template_lock_version=active_template.lock_version,
        digest=budget_policy_digest(document),
        document=document,
        source=source,
    )


__all__ = ["EffectiveBudgetPolicy", "resolve_effective_budget_policy"]
