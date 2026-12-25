from decimal import Decimal

from agentflow_core.budget.active_policy import ActiveBudgetPolicy
from agentflow_core.budget.effective_policy import resolve_effective_budget_policy
from agentflow_core.budget.policy import BudgetPolicyDocument
from agentflow_core.budget.policy_store import budget_policy_digest
from agentflow_core.plugins.budget_context import BudgetContext, BudgetSubject
from agentflow_core.plugins.contracts import ScopeRef


def _active() -> ActiveBudgetPolicy:
    document = BudgetPolicyDocument(monthly_cap_usd="100")
    return ActiveBudgetPolicy(
        policy_id="account-default",
        version=3,
        lock_version=7,
        digest=budget_policy_digest(document),
        document=document,
    )


def test_effective_policy_uses_template_without_scoped_override() -> None:
    context = BudgetContext(
        provider="customer",
        primarySubject=BudgetSubject(provider="customer", subjectType="account", subjectId="account-a"),
        policyTemplateId="account-default",
    )

    effective = resolve_effective_budget_policy(
        budget_context=context,
        active_template=_active(),
    )

    assert effective.document.monthly_cap_usd == Decimal("100.00000000")
    assert effective.digest == _active().digest
    assert effective.source == {
        "kind": "policy_template",
        "policy_id": "account-default",
        "version": 3,
    }


def test_effective_policy_applies_trusted_scoped_cap_and_changes_digest() -> None:
    account = ScopeRef(provider="customer", scope_type="account", scope_id="account-a")
    context = BudgetContext(
        provider="customer",
        primarySubject=BudgetSubject(provider="customer", subjectType="account", subjectId="account-a"),
        policyTemplateId="account-default",
        overridePath=(account,),
        allowanceOverrideScope=account,
        allowanceOverrideUsd="42.50",
        allowanceSourceVersion="scoped-document-digest",
    )

    effective = resolve_effective_budget_policy(
        budget_context=context,
        active_template=_active(),
    )

    assert effective.document.monthly_cap_usd == Decimal("42.50000000")
    assert effective.digest != _active().digest
    assert effective.source["kind"] == "scoped_override"
    assert effective.source["scope_id"] == "account-a"
    assert effective.source["source_version"] == "scoped-document-digest"
