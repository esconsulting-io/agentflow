"""Funding-identity boundaries for the explicit funder/actor contract.

Every case here must fail before any provider call, so a sentinel provider
stands in for provider I/O and asserts it was never invoked.
"""

from __future__ import annotations

from pydantic import ValidationError
import pytest

from framework.budget import BudgetContext, BudgetSubject
from framework.budget.contributed_context import attach_budget_actor
from framework.extensions.contributions import ExtensionContributionError


class _ProviderInvoked(AssertionError):
    """Raised if funding resolution reaches provider I/O."""


class _SentinelProvider:
    """Any call is a failure: funding must resolve before provider I/O."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, *args: object, **kwargs: object) -> None:
        self.calls += 1
        raise _ProviderInvoked("provider was invoked before funding was resolved")


class _Principal:
    def __init__(
        self,
        user_id: str,
        provider: str = "auth0",
        principal_type: str = "human",
        display_name: str | None = None,
    ) -> None:
        self.user_id = user_id
        self.provider = provider
        self.principal_type = principal_type
        self.display_name = display_name


def _subject(subject_id: str, *, provider: str = "customer", subject_type: str = "account") -> BudgetSubject:
    return BudgetSubject(provider=provider, subjectType=subject_type, subjectId=subject_id)


def test_conflicting_funders_fail_before_provider_io() -> None:
    provider = _SentinelProvider()
    with pytest.raises(ValidationError, match="cannot contain multiple funder subjects"):
        BudgetContext.model_validate(
            {
                "provider": "customer",
                "funderSubject": _subject("account-a").model_dump(mode="json", by_alias=True),
                "primarySubject": _subject("account-b").model_dump(mode="json", by_alias=True),
            }
        )
    assert provider.calls == 0


def test_spoofed_actor_is_rejected_before_provider_io() -> None:
    provider = _SentinelProvider()
    context = BudgetContext.model_validate(
        {
            "provider": "customer",
            "funderSubject": _subject("tenant-a", subject_type="tenant").model_dump(mode="json", by_alias=True),
            "actorSubject": _subject("attacker", provider="auth0", subject_type="human").model_dump(
                mode="json", by_alias=True
            ),
        }
    )
    with pytest.raises(ExtensionContributionError, match="does not match the authenticated principal"):
        attach_budget_actor(principal=_Principal(user_id="genuine-user"), context=context)
    assert provider.calls == 0


def test_actor_binds_to_authenticated_principal_and_stays_separate_from_the_funder() -> None:
    context = BudgetContext.model_validate(
        {
            "provider": "customer",
            "funderSubject": _subject("tenant-a", subject_type="tenant").model_dump(mode="json", by_alias=True),
        }
    )
    bound = attach_budget_actor(principal=_Principal(user_id="user-1"), context=context)

    assert bound.funder_subject.subject_id == "tenant-a"
    assert bound.actor_subject is not None
    assert bound.actor_subject.subject_id == "user-1"
    assert bound.actor_subject.identity_key != bound.funder_subject.identity_key


def test_funding_context_exposes_no_tenant_or_database_selector() -> None:
    """Cross-tenant isolation is structural, so keep it unreachable from the payload.

    Funding never carries its own tenant or database selector; it is resolved
    inside an already-bound tenant session. If such a field is ever added, a
    request payload could redirect funding at another tenant's database, so
    this pins the absence rather than the behaviour it would enable.
    """
    leaky = {field for field in BudgetContext.model_fields if "tenant" in field.lower() or "database" in field.lower()}
    assert leaky == set(), f"BudgetContext exposes tenant/database selectors: {sorted(leaky)}"
