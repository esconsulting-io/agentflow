"""Provider-owned definitions must be validated before any scoped budget write."""

import pytest

from framework.extensions import budget_context
from framework.extensions.contributions import ExtensionContributionError


def test_scoped_budget_validation_requires_owner_and_preserves_snapshot():
    snapshot = budget_context.snapshot_budget_contributions()
    calls = []

    def validate(*, scope_type, document):
        calls.append((scope_type, document))
        if set(document) != {"limit"}:
            raise ValueError("invalid budget definition")

    try:
        with pytest.raises(ValueError, match="no registered budget definition validator"):
            budget_context.validate_scoped_budget_definition(
                provider="test-budget-owner", scope_type="account", document={"limit": 10}
            )
        budget_context.register_scoped_budget_definition_validator("test-budget-owner", validate)
        registered = budget_context.snapshot_budget_contributions()
        budget_context.validate_scoped_budget_definition(
            provider="test-budget-owner", scope_type="account", document={"limit": 10}
        )
        assert calls == [("account", {"limit": 10})]
        with pytest.raises(ValueError, match="invalid budget definition"):
            budget_context.validate_scoped_budget_definition(
                provider="test-budget-owner", scope_type="account", document={"typo": 10}
            )
        with pytest.raises(ExtensionContributionError, match="already registered"):
            budget_context.register_scoped_budget_definition_validator("test-budget-owner", lambda **_: None)
        budget_context.restore_budget_contributions(snapshot)
        with pytest.raises(ValueError, match="no registered budget definition validator"):
            budget_context.validate_scoped_budget_definition(
                provider="test-budget-owner", scope_type="account", document={"limit": 10}
            )
        budget_context.restore_budget_contributions(registered)
        budget_context.validate_scoped_budget_definition(
            provider="test-budget-owner", scope_type="account", document={"limit": 20}
        )
        assert calls[-1] == ("account", {"limit": 20})
    finally:
        budget_context.restore_budget_contributions(snapshot)


def test_async_budget_validator_cannot_silently_skip_validation():
    async def validate(**kwargs):
        raise ValueError("invalid")

    class AsyncValidator:
        async def __call__(self, **kwargs):
            raise ValueError("invalid")

    for validator in (validate, AsyncValidator()):
        with pytest.raises(ExtensionContributionError, match="synchronous"):
            budget_context.register_scoped_budget_definition_validator("async-budget-owner", validator)


@pytest.mark.parametrize("result", [False, True, "invalid"])
def test_budget_validator_must_raise_to_reject_and_return_none(result):
    snapshot = budget_context.snapshot_budget_contributions()
    try:
        budget_context.register_scoped_budget_definition_validator("bad-result-owner", lambda **_: result)
        with pytest.raises(ValueError, match="return None"):
            budget_context.validate_scoped_budget_definition(
                provider="bad-result-owner", scope_type="account", document={"limit": 10}
            )
    finally:
        budget_context.restore_budget_contributions(snapshot)
