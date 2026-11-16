from decimal import Decimal

import pytest

from framework.budget.context import BudgetContext, BudgetGuardrailIdentity, BudgetSubject
from framework.budget.policy import BudgetPolicyDocument
from framework.budget.resolution import (
    BudgetAttemptDimensions,
    BudgetPolicyResolutionUnavailable,
    resolve_budget_counters,
)


def _subject() -> BudgetSubject:
    return BudgetSubject(provider="test", subjectType="account", subjectId="account-1")


def _context(
    *,
    identity: BudgetGuardrailIdentity | None = None,
    enabled: tuple[str, ...] = ("team", "user"),
) -> BudgetContext:
    return BudgetContext(
        provider="test",
        primarySubject=_subject(),
        guardrailIdentity=identity,
        enabledGuardrailKinds=enabled,
    )


def test_resolves_primary_user_team_and_attempt_rules_in_canonical_order() -> None:
    subject = _subject()
    policy = BudgetPolicyDocument(
        monthly_cap_usd="1000",
        user_budget_enabled=True,
        user_monthly_cap_usd="100",
        counter_rules={
            "team-sales": {
                "counter_kind": "team",
                "selector": {"team_id": "sales"},
                "monthly_cap_usd": "500",
            },
            "model-mini": {
                "counter_kind": "model_family",
                "selector": {"model_family": "mini"},
                "monthly_cap_usd": "250",
            },
            "other-provider": {
                "counter_kind": "provider",
                "selector": {"provider": "other"},
                "monthly_cap_usd": "1",
            },
        },
    )
    counters = resolve_budget_counters(
        budget_context=_context(
            identity=BudgetGuardrailIdentity.resolved(
                subject,
                source_version="test/v1",
                user_id="user-1",
                team_ids=("sales",),
            )
        ),
        policy=policy,
        reservation_usd=Decimal("2.5"),
        attempt_dimensions=BudgetAttemptDimensions(model_family="mini", provider="openai"),
    )

    assert {counter.counter_kind for counter in counters} == {"primary", "user", "team", "model_family"}
    assert all(counter.subject_key == counters[0].subject_key for counter in counters)
    assert all(counter.reservation_usd == Decimal("2.50000000") for counter in counters)
    assert tuple(counter.counter_key for counter in counters) == tuple(
        sorted(counter.counter_key for counter in counters)
    )


@pytest.mark.parametrize("status", ["unavailable", "over_k"])
def test_enabled_team_rules_fail_closed_when_trusted_identity_is_unavailable(status: str) -> None:
    subject = _subject()
    identity = (
        BudgetGuardrailIdentity.unavailable(subject)
        if status == "unavailable"
        else BudgetGuardrailIdentity.over_k(subject)
    )
    policy = BudgetPolicyDocument(
        monthly_cap_usd="1000",
        counter_rules={
            "team-sales": {
                "counter_kind": "team",
                "selector": {"team_id": "sales"},
                "monthly_cap_usd": "500",
            }
        },
    )

    with pytest.raises(BudgetPolicyResolutionUnavailable):
        resolve_budget_counters(
            budget_context=_context(identity=identity),
            policy=policy,
            reservation_usd=Decimal("1"),
            attempt_dimensions=BudgetAttemptDimensions(),
        )


def test_enabled_user_budget_fails_closed_when_user_identity_is_missing() -> None:
    subject = _subject()
    policy = BudgetPolicyDocument(
        monthly_cap_usd="1000",
        user_budget_enabled=True,
        user_monthly_cap_usd="100",
    )

    with pytest.raises(BudgetPolicyResolutionUnavailable):
        resolve_budget_counters(
            budget_context=_context(identity=BudgetGuardrailIdentity.resolved_empty(subject, source_version="test/v1")),
            policy=policy,
            reservation_usd=Decimal("1"),
            attempt_dimensions=BudgetAttemptDimensions(),
        )


def test_fabrikam_style_context_disables_user_and_team_counters() -> None:
    policy = BudgetPolicyDocument(
        monthly_cap_usd="1000",
        user_budget_enabled=True,
        user_monthly_cap_usd="100",
        counter_rules={
            "team-sales": {
                "counter_kind": "team",
                "selector": {"team_id": "sales"},
                "monthly_cap_usd": "500",
            }
        },
    )

    counters = resolve_budget_counters(
        budget_context=_context(enabled=()),
        policy=policy,
        reservation_usd=Decimal("1"),
        attempt_dimensions=BudgetAttemptDimensions(),
    )

    assert [counter.counter_kind for counter in counters] == ["primary"]


def test_attempt_dimensions_reject_untrusted_non_normalized_values() -> None:
    with pytest.raises(ValueError, match="requested_model"):
        BudgetAttemptDimensions(requested_model=" model ")


@pytest.mark.asyncio
async def test_tenant_seeded_context_resolves_a_user_counter_once_identity_is_bound() -> None:
    """A credential outside the runtime-session flow must still carry an identity.

    Non-Bridge credentials are seeded with a bare tenant-primary context, which
    advertises the user guardrail but supplies no identity to satisfy it. A
    tenant whose policy enables a per-user cap then fails closed on every
    provider attempt - not because the operator misconfigured anything, but
    because the identity was never bound from the principal that authenticated
    the request.
    """

    from framework.budget.contributed_context import attach_budget_guardrail_identity
    from framework.budget.providers import tenant_budget_context
    from framework.identity.principal import AuthenticatedPrincipal, PrincipalRef
    from framework.plugins.principal_adapter import to_plugin_auth_principal

    principal = AuthenticatedPrincipal(
        identity=PrincipalRef(
            provider="contoso",
            issuer="https://auth.example.test/",
            subject="auth0|budget-user",
            kind="human",
        ),
        tenant_name="contoso",
    )
    policy = BudgetPolicyDocument(
        monthly_cap_usd=Decimal("100.00"),
        user_budget_enabled=True,
        user_monthly_cap_usd=Decimal("25.00"),
    )
    seeded = tenant_budget_context("contoso")
    assert seeded.guardrail_identity is None

    with pytest.raises(BudgetPolicyResolutionUnavailable):
        resolve_budget_counters(
            budget_context=seeded,
            policy=policy,
            reservation_usd=Decimal("0.01"),
            attempt_dimensions=BudgetAttemptDimensions(),
        )

    bound = await attach_budget_guardrail_identity(principal=to_plugin_auth_principal(principal), context=seeded)

    assert bound.guardrail_identity is not None
    assert bound.guardrail_identity.user_id == principal.user_id
    counters = resolve_budget_counters(
        budget_context=bound,
        policy=policy,
        reservation_usd=Decimal("0.01"),
        attempt_dimensions=BudgetAttemptDimensions(),
    )
    user_counters = [counter for counter in counters if counter.counter_kind == "user"]
    assert len(user_counters) == 1
    assert dict(user_counters[0].dimensions) == {"user_id": principal.user_id}
    assert user_counters[0].monthly_cap_usd == Decimal("25.00")


def test_provider_admission_falls_back_to_the_bound_principal_context() -> None:
    """Work with no request context still admits against its principal's context.

    Sleep-time memory, wiki curation, batch and scheduled jobs never assemble a
    request context, so the explicit and ambient lookups both miss. Their
    principal carries a context resolved through the same seam, and without
    consulting it every provider attempt from a worker is refused for lack of a
    trusted context that was available the whole time.
    """

    from framework.budget.providers import tenant_budget_context
    from framework.context.tool_context import set_auth_principal
    from framework.identity.principal import AuthenticatedPrincipal, PrincipalRef
    from framework.llm.litellm_service import _budget_context_for_provider_attempt

    expected = tenant_budget_context("contoso")
    principal = AuthenticatedPrincipal(
        identity=PrincipalRef(
            provider="agentflow",
            issuer="agentflow://internal-proxy",
            subject="background-worker",
            kind="service",
        ),
        tenant_name="contoso",
        runtime_budget_context=expected,
    )

    set_auth_principal(None)
    try:
        assert _budget_context_for_provider_attempt(None) is None
        set_auth_principal(principal)
        assert _budget_context_for_provider_attempt(None) == expected
    finally:
        set_auth_principal(None)
