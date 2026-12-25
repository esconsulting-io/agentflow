from decimal import Decimal

from pydantic import ValidationError
import pytest

from agentflow_core.budget.policy import (
    MAX_BUDGET_COUNTER_RULES,
    BudgetCounterRule,
    BudgetPolicyDocument,
    exact_usd,
    registered_counter_rule_types,
)


def test_money_amount_contract_rounds_usage_amounts_up_to_counter_precision() -> None:
    assert exact_usd("0.000000001") == Decimal("0.00000001")
    assert exact_usd("1.234567891") == Decimal("1.23456790")
    with pytest.raises(ValueError, match="finite and non-negative"):
        exact_usd("NaN")


@pytest.mark.parametrize(
    "document",
    [
        {"monthly_cap_usd": "1.000000001"},
        {"monthly_cap_usd": "10", "user_monthly_cap_usd": "1.000000001"},
        {
            "monthly_cap_usd": "10",
            "counter_rules": {
                "provider-openai": {
                    "counter_kind": "provider",
                    "selector": {"provider": "openai"},
                    "monthly_cap_usd": "1.000000001",
                }
            },
        },
    ],
)
def test_policy_caps_reject_values_finer_than_counter_storage(document: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        BudgetPolicyDocument.model_validate(document)


def test_policy_document_normalizes_rules_and_rejects_semantic_duplicates() -> None:
    rule = {
        "counter_kind": "provider",
        "selector": {"provider": "openai"},
        "monthly_cap_usd": "20",
    }
    policy = BudgetPolicyDocument(monthly_cap_usd="100", counter_rules={"provider-openai": rule})
    assert policy.counter_rules["provider-openai"].monthly_cap_usd == Decimal("20.00000000")

    with pytest.raises(ValidationError, match="duplicate semantic"):
        BudgetPolicyDocument(
            monthly_cap_usd="100",
            counter_rules={"one": rule, "two": rule},
        )


def test_enabled_user_guardrail_requires_an_explicit_portable_default() -> None:
    with pytest.raises(ValidationError, match="require user_monthly_cap_usd"):
        BudgetPolicyDocument(monthly_cap_usd="100", user_budget_enabled=True)

    policy = BudgetPolicyDocument(
        monthly_cap_usd="100",
        user_budget_enabled=True,
        user_monthly_cap_usd="7.5",
    )
    assert policy.user_monthly_cap_usd == Decimal("7.50000000")


def test_policy_rules_accept_only_registered_selector_shapes() -> None:
    with pytest.raises(ValidationError, match="require selector"):
        BudgetCounterRule(
            counter_kind="model_family",
            selector={"served_model": "premium"},
            monthly_cap_usd="20",
        )
    with pytest.raises(ValidationError, match="normalized"):
        BudgetCounterRule(
            counter_kind="team",
            selector={"team_id": " team-a"},
            monthly_cap_usd="20",
        )


def test_policy_rule_map_is_bounded() -> None:
    rules = {
        f"team-{index}": {
            "counter_kind": "team",
            "selector": {"team_id": f"team-{index}"},
            "monthly_cap_usd": "1",
        }
        for index in range(MAX_BUDGET_COUNTER_RULES + 1)
    }
    with pytest.raises(ValidationError, match="at most 128"):
        BudgetPolicyDocument(monthly_cap_usd="100", counter_rules=rules)


def test_admin_writes_do_not_advertise_or_accept_unenforced_rules() -> None:
    from agentflow_core.app.endpoints.budget import BudgetPolicyTemplateUpdateRequest, BudgetUpdateRequest

    rules = {"p": {"counter_kind": "provider", "selector": {"provider": "openai"}, "monthly_cap_usd": 10}}
    assert not registered_counter_rule_types()
    with pytest.raises(ValueError):
        BudgetUpdateRequest.model_validate({"counter_rules": rules})
    with pytest.raises(ValueError):
        BudgetPolicyTemplateUpdateRequest.model_validate(
            {"expected_lock_version": 1, "document": {"monthly_cap_usd": 100, "counter_rules": rules}}
        )
    assert BudgetPolicyDocument.model_validate({"monthly_cap_usd": 100, "counter_rules": rules}).counter_rules
