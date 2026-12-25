"""The composition snapshot is stable, validated and detached from registry state."""

from dataclasses import replace

import pytest

from agentflow_core.budget.contributed_context import snapshot_budget_policy_defaults
from agentflow_core.budget.contributions import (
    register_budget_policy_template_default,
    restore_budget_contributions,
    snapshot_budget_contributions,
)
from agentflow_core.budget.policy import BudgetPolicyDocument


def test_policy_snapshot_includes_builtin_and_is_detached():
    original = snapshot_budget_contributions()
    try:
        restore_budget_contributions(replace(original, primary_context_provider=None))
        register_budget_policy_template_default("zz-test", BudgetPolicyDocument(monthly_cap_usd="17"))
        snapshot = snapshot_budget_policy_defaults()
        assert [name for name, _ in snapshot] == sorted(name for name, _ in snapshot)
        assert dict(snapshot)["default"].monthly_cap_usd >= 0
        assert dict(snapshot)["zz-test"].monthly_cap_usd == 17
        register_budget_policy_template_default("aa-test", BudgetPolicyDocument(monthly_cap_usd="12"))
        assert "aa-test" not in dict(snapshot)
        assert dict(snapshot)["zz-test"] is not dict(snapshot_budget_policy_defaults())["zz-test"]
    finally:
        restore_budget_contributions(original)


def test_extension_composition_only_initializes_its_registered_templates():
    original = snapshot_budget_contributions()
    try:
        restore_budget_contributions(replace(original, primary_context_provider=lambda **_kwargs: None))
        assert "default" not in dict(snapshot_budget_policy_defaults())
        register_budget_policy_template_default("default", BudgetPolicyDocument(monthly_cap_usd="13"))
        assert dict(snapshot_budget_policy_defaults())["default"].monthly_cap_usd == 13
    finally:
        restore_budget_contributions(original)


def test_snapshot_revalidates_documents():
    original = snapshot_budget_contributions()
    try:
        register_budget_policy_template_default("bad-test", BudgetPolicyDocument.model_construct(monthly_cap_usd=-1))
        with pytest.raises(ValueError):
            snapshot_budget_policy_defaults()
    finally:
        restore_budget_contributions(original)
