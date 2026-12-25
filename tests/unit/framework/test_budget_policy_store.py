from agentflow_core.budget.policy import BudgetPolicyDocument
from agentflow_core.budget.policy_defaults import registered_budget_policy_default
from agentflow_core.budget.policy_store import budget_policy_digest


def test_policy_digest_is_canonical_across_equivalent_input_shapes() -> None:
    left = BudgetPolicyDocument(monthly_cap_usd="100.00000000")
    right = BudgetPolicyDocument.model_validate(
        {
            "monthly_cap_usd": 100,
            "counter_rules": {},
            "user_budget_enabled": False,
        }
    )

    assert budget_policy_digest(left) == budget_policy_digest(right)


def test_core_default_preserves_optional_per_user_budget() -> None:
    policy = registered_budget_policy_default("default")

    assert policy.user_budget_enabled
    assert policy.user_monthly_cap_usd is not None
