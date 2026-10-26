from __future__ import annotations

from pathlib import Path

from pydantic import ValidationError
import pytest

from framework.budget import (
    BudgetContext,
    BudgetGuardrailIdentity,
    BudgetLineageRef,
    BudgetPolicyDocument,
    BudgetSubject,
    budget_context_scope,
    get_current_budget_context,
)
from framework.extensions import (
    BudgetReportingEntitlement,
    get_budget_policy_template_default,
    register_budget_guardrail_identity_contributor,
    register_budget_policy_template_default,
    register_budget_primary_context_provider,
    register_budget_reporting_entitlement_provider,
    register_budget_reporting_subject_label_provider,
    resolve_budget_context,
    resolve_budget_primary_context,
    resolve_budget_reporting_entitlement,
    resolve_budget_reporting_subject_labels,
)
from framework.extensions.budget_context import restore_budget_contributions, snapshot_budget_contributions
from framework.extensions.contributions import ExtensionContributionError
from framework.extensions.loader import ExtensionLoadError, load_extensions
from framework.extensions.registry import ExtensionRegistry
from framework.plugins.contracts import AuthPrincipal, ScopeRef

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def restore_contributions():
    snapshot = snapshot_budget_contributions()
    try:
        yield
    finally:
        restore_budget_contributions(snapshot)


def _subject(subject_id: str = "account-a", *, display_name: str | None = None) -> BudgetSubject:
    return BudgetSubject(
        provider="customer",
        subject_type="account",
        subject_id=subject_id,
        display_name=display_name,
    )


def test_budget_context_treats_subject_identity_as_opaque_and_bounded() -> None:
    primary = _subject()
    lineage = BudgetLineageRef(
        provider="customer",
        subject_type="account",
        subject_id="account-a",
        display_name="Account A",
    )

    with pytest.raises(ValidationError, match="reporting_lineage entries must be unique"):
        BudgetContext(
            provider="customer",
            primary_subject=primary,
            reporting_lineage=(lineage, lineage.model_copy(update={"display_name": "Renamed"})),
        )
    with pytest.raises(ValidationError, match="override_path must use the budget context provider"):
        BudgetContext(
            provider="customer",
            primary_subject=primary,
            override_path=(ScopeRef(provider="other", scope_type="account", scope_id="account-a"),),
        )
    with pytest.raises(ValidationError, match="at most 512"):
        _subject("a" * 513)


def test_budget_context_round_trips_aliases_and_restores_nested_binding() -> None:
    context = BudgetContext.model_validate(
        {
            "provider": "customer",
            "primarySubject": {
                "provider": "customer",
                "subjectType": "account",
                "subjectId": "account-a",
            },
            "overridePath": [
                {"provider": "customer", "scopeType": "product", "scopeId": "product-a"},
                {"provider": "customer", "scopeType": "account", "scopeId": "account-a"},
            ],
            "allowanceOverrideScope": {
                "provider": "customer",
                "scopeType": "account",
                "scopeId": "account-a",
            },
            "allowanceOverrideUsd": "75.50",
            "allowanceSourceVersion": "override-v1",
        }
    )

    payload = context.model_dump(mode="json", by_alias=True, exclude_none=True)
    assert payload["funderSubject"]["subjectId"] == "account-a"
    assert "primarySubject" not in payload

    assert get_current_budget_context() is None
    with budget_context_scope(context):
        assert get_current_budget_context() is context
        with budget_context_scope(None):
            assert get_current_budget_context() is None
        assert get_current_budget_context() is context
    assert get_current_budget_context() is None


def test_budget_context_rejects_ambiguous_funders() -> None:
    with pytest.raises(ValidationError, match="cannot contain multiple funder subjects"):
        BudgetContext.model_validate(
            {
                "provider": "customer",
                "funderSubject": _subject("account-a").model_dump(mode="json", by_alias=True),
                "primarySubject": _subject("account-b").model_dump(mode="json", by_alias=True),
            }
        )


def test_budget_context_requires_complete_allowance_override_provenance() -> None:
    path = (ScopeRef(provider="customer", scope_type="account", scope_id="account-a"),)

    with pytest.raises(ValidationError, match="must be provided together"):
        BudgetContext(
            provider="customer",
            primary_subject=_subject(),
            override_path=path,
            allowance_override_scope=path[0],
        )

    with pytest.raises(ValidationError, match="must be provided together"):
        BudgetContext(
            provider="customer",
            primary_subject=_subject(),
            override_path=path,
            allowance_override_scope=path[0],
            allowance_override_usd="10",
        )


@pytest.mark.asyncio
async def test_budget_context_defaults_to_tenant_and_composes_subject_local_user() -> None:
    principal = AuthPrincipal(
        provider="default",
        issuer="agentflow",
        subject="user-1",
        principal_type="user",
        user_id="user-1",
    )

    context = await resolve_budget_context(principal=principal, tenant_name="tenant-a", scope_path=None)

    assert context.primary_subject.subject_type == "tenant"
    assert context.primary_subject.subject_id == "tenant-a"
    assert context.funder_subject == context.primary_subject
    assert context.actor_subject is not None
    assert context.actor_subject.subject_type == "user"
    assert context.actor_subject.subject_id == "user-1"
    assert context.effective_attribution_subject == context.funder_subject
    assert context.guardrail_identity is not None
    assert context.guardrail_identity.user_id == "user-1"
    assert context.guardrail_identity.primary_subject.identity_key == context.primary_subject.identity_key


@pytest.mark.asyncio
async def test_budget_contributions_are_single_owner_and_primary_bound() -> None:
    principal = AuthPrincipal(provider="customer", issuer="customer", subject="user-1", user_id="user-1")

    async def primary_provider(*, principal, tenant_name, scope_path):
        _ = (principal, tenant_name, scope_path)
        return BudgetContext(provider="customer", primary_subject=_subject())

    async def competing_provider(**kwargs):
        return await primary_provider(**kwargs)

    register_budget_primary_context_provider(primary_provider)
    register_budget_primary_context_provider(primary_provider)
    with pytest.raises(ExtensionContributionError, match="already registered"):
        register_budget_primary_context_provider(competing_provider)

    async def wrong_identity(*, principal, budget_context):
        _ = (principal, budget_context)
        return BudgetGuardrailIdentity.resolved_empty(_subject("account-b"), source_version="customer/v1")

    register_budget_guardrail_identity_contributor(wrong_identity)
    with pytest.raises(ExtensionContributionError, match="different primary subject"):
        await resolve_budget_context(principal=principal, tenant_name="tenant-a", scope_path=None)


@pytest.mark.asyncio
async def test_budget_context_actor_is_bound_to_the_authenticated_principal() -> None:
    principal = AuthPrincipal(provider="customer-auth", issuer="customer", subject="user-1", user_id="user-1")

    async def primary_provider(*, principal, tenant_name, scope_path):
        _ = (principal, tenant_name, scope_path)
        return BudgetContext(
            provider="customer",
            funderSubject=_subject(),
            actorSubject=BudgetSubject(provider="customer", subjectType="user", subjectId="different-user"),
        )

    register_budget_primary_context_provider(primary_provider)
    with pytest.raises(ExtensionContributionError, match="actor does not match the authenticated principal"):
        await resolve_budget_context(principal=principal, tenant_name="tenant-a", scope_path=None)


@pytest.mark.asyncio
async def test_reporting_entitlement_is_current_and_provider_owned() -> None:
    principal = AuthPrincipal(provider="customer", issuer="customer", subject="user-1")
    context = BudgetContext(provider="customer", primary_subject=_subject())

    assert (
        await resolve_budget_reporting_entitlement(
            principal=principal,
            tenant_name="tenant-a",
            scope_path=None,
            budget_context=context,
        )
    ).mode == "all"

    async def provider(**kwargs):
        _ = kwargs
        return BudgetReportingEntitlement.for_attribution_subjects((_subject(),))

    register_budget_reporting_entitlement_provider(provider)
    entitlement = await resolve_budget_reporting_entitlement(
        principal=principal,
        tenant_name="tenant-a",
        scope_path=None,
        budget_context=context,
    )
    assert entitlement.attribution_subjects[0].identity_key == _subject().identity_key


@pytest.mark.parametrize("partition", ["", "account-a", "scope:v1:sha256:" + "A" * 64])
def test_reporting_entitlement_rejects_noncanonical_conversation_partitions(partition: str) -> None:
    with pytest.raises(ValidationError, match="reporting conversation partitions must be canonical scope keys"):
        BudgetReportingEntitlement.for_attribution_subjects(
            (_subject(),), conversation_scope_partition_keys=(partition,)
        )


@pytest.mark.asyncio
async def test_reporting_subject_labels_preserve_opaque_identity() -> None:
    principal = AuthPrincipal(provider="customer", issuer="customer", subject="user-1")
    context = BudgetContext(provider="customer", primary_subject=_subject())
    subjects = (_subject(), _subject("account-b"))

    async def provider(*, principal, tenant_name, budget_context, subjects):
        _ = (principal, tenant_name, budget_context)
        return tuple(
            subject.model_copy(update={"display_name": f"Label {index}"}) for index, subject in enumerate(subjects)
        )

    register_budget_reporting_subject_label_provider(provider)
    labeled = await resolve_budget_reporting_subject_labels(
        principal=principal,
        tenant_name="tenant-a",
        budget_context=context,
        subjects=subjects,
    )

    assert [subject.identity_key for subject in labeled] == [subject.identity_key for subject in subjects]
    assert [subject.display_name for subject in labeled] == ["Label 0", "Label 1"]


def test_policy_template_defaults_are_idempotent_but_not_overwritable() -> None:
    original = BudgetPolicyDocument(monthly_cap_usd="100")
    register_budget_policy_template_default("independent-account", original)
    register_budget_policy_template_default("independent-account", original)

    assert get_budget_policy_template_default("independent-account") == original
    with pytest.raises(ExtensionContributionError, match="different default"):
        register_budget_policy_template_default(
            "independent-account",
            BudgetPolicyDocument(monthly_cap_usd="200"),
        )


def test_failed_extension_registration_restores_every_budget_contribution(
    tmp_path: Path,
    monkeypatch,
) -> None:
    module = tmp_path / "broken_budget_extension.py"
    module.write_text(
        "\n".join(
            [
                "from framework.budget import BudgetContext, BudgetPolicyDocument, BudgetSubject",
                "from framework.extensions import AgentFlowExtension",
                "from framework.extensions import register_budget_policy_template_default",
                "async def provider(**kwargs):",
                (
                    "    return BudgetContext(provider='broken', "
                    "primarySubject=BudgetSubject(provider='broken', subjectType='account', subjectId='a'))"
                ),
                "def register():",
                "    register_budget_policy_template_default('broken', BudgetPolicyDocument(monthly_cap_usd='1'))",
                "    raise RuntimeError('registration failed')",
                "extension = AgentFlowExtension(id='broken-budget', version='1.0.0', register=register)",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))

    with pytest.raises(ExtensionLoadError, match="registration failed"):
        load_extensions(["broken_budget_extension"], registry=ExtensionRegistry())

    assert get_budget_policy_template_default("broken") is None


@pytest.mark.asyncio
async def test_primary_provider_must_resolve_instead_of_falling_back_silently() -> None:
    async def missing_provider(**kwargs):
        _ = kwargs
        return None

    register_budget_primary_context_provider(missing_provider)
    with pytest.raises(ExtensionContributionError, match="did not resolve"):
        await resolve_budget_primary_context(
            principal=AuthPrincipal(provider="customer", issuer="customer", subject="user-1"),
            tenant_name="tenant-a",
            scope_path=None,
        )
