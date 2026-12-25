"""Host-side resolution of budget context, reporting, and scoped funding from extension contributions."""

from __future__ import annotations

from agentflow_core.budget.contributions import (
    BudgetReportingEntitlement,
    ScopedBudgetFundingDefinition,
    get_budget_guardrail_identity_contributor,
    get_budget_policy_template_defaults,
    get_budget_primary_context_provider,
    get_budget_reporting_entitlement_provider,
    get_budget_reporting_subject_label_provider,
    get_scoped_budget_definition_validator,
    get_scoped_budget_funding_resolver,
)
from agentflow_core.budget.policy import BudgetPolicyDocument
from agentflow_core.budget.policy_defaults import registered_budget_policy_default
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.exceptions import ExtensionContributionError
from agentflow_core.plugins.budget_context import BudgetContext, BudgetGuardrailIdentity, BudgetSubject
from agentflow_core.plugins.contracts import AuthPrincipal, ScopePath, ScopeRef
from agentflow_core.utils.usd import usd_units


def resolve_scoped_budget_funding(*, scope: ScopeRef, document: dict[str, object]) -> ScopedBudgetFundingDefinition:
    resolver = get_scoped_budget_funding_resolver(scope.provider)
    if resolver is None:
        raise ValueError(f"Provider {scope.provider!r} has no registered budget funding resolver")
    result = resolver(scope=scope, document=document)
    if not isinstance(result, ScopedBudgetFundingDefinition):
        raise ValueError("budget funding resolver returned an invalid definition")
    if (
        not isinstance(result.subjects, tuple)
        or not 1 <= len(result.subjects) <= 8
        or any(
            not isinstance(subject, BudgetSubject) or subject.provider != scope.provider for subject in result.subjects
        )
        or len({subject.identity_key for subject in result.subjects}) != len(result.subjects)
        or not result.policy_template_id
        or result.policy_template_id != result.policy_template_id.strip()
    ):
        raise ValueError("budget funding definition must contain bounded, unique, same-provider subjects")
    if result.allowance_override_usd is not None:
        usd_units(result.allowance_override_usd)
    return result


def validate_scoped_budget_definition(*, provider: str, scope_type: str, document: dict[str, object]) -> None:
    """Fail closed for an unowned definition; clearing overrides remains possible."""

    if not isinstance(document, dict):
        raise ValueError("scoped budget definition must be an object")
    if not document:
        return
    validator = get_scoped_budget_definition_validator(provider)
    if validator is None:
        raise ValueError(f"Provider {provider!r} has no registered budget definition validator")
    result = validator(scope_type=scope_type, document=document)
    if result is not None:
        raise ValueError("budget definition validator must return None or raise a validation error")


def _authenticated_actor_subject(*, principal: AuthPrincipal) -> BudgetSubject:
    """Project one verified principal into the immutable budget snapshot."""

    return BudgetSubject(
        provider=principal.provider,
        subjectType=principal.principal_type,
        subjectId=principal.user_id or principal.subject,
        displayName=principal.display_name,
    )


def attach_budget_actor(*, principal: AuthPrincipal, context: BudgetContext) -> BudgetContext:
    """Bind the authenticated actor without allowing an extension to replace it."""

    actor = _authenticated_actor_subject(principal=principal)
    if context.actor_subject is not None:
        if context.actor_subject.identity_key != actor.identity_key:
            raise ExtensionContributionError("budget context actor does not match the authenticated principal")
        return context
    return context.model_copy(update={"actor_subject": actor})


def snapshot_budget_policy_defaults() -> tuple[tuple[str, BudgetPolicyDocument], ...]:
    """Validated, detached defaults for this composition, in template order."""
    defaults = get_budget_policy_template_defaults()
    if get_budget_primary_context_provider() is None and "default" not in defaults:
        defaults["default"] = registered_budget_policy_default("default")
    return tuple(
        (template_id, BudgetPolicyDocument.model_validate(document.model_dump()))
        for template_id, document in sorted(defaults.items())
    )


async def resolve_budget_primary_context(
    *,
    principal: AuthPrincipal,
    tenant_name: str,
    scope_path: ScopePath | None,
) -> BudgetContext:
    """Resolve the configured primary context or the built-in tenant default."""

    provider = get_budget_primary_context_provider()
    if provider is None:
        return tenant_budget_context(tenant_name)
    context = await provider(principal=principal, tenant_name=tenant_name, scope_path=scope_path)
    if context is None:
        raise ExtensionContributionError("budget primary-context provider did not resolve a context")
    if not isinstance(context, BudgetContext):
        raise TypeError("budget primary-context provider must return BudgetContext or None")
    return context


async def attach_budget_guardrail_identity(
    *,
    principal: AuthPrincipal,
    context: BudgetContext,
) -> BudgetContext:
    """Bind one trusted guardrail identity to an already-resolved primary context.

    Separate from :func:`resolve_budget_context` because a caller that already
    knows its primary subject still needs the identity. A context carrying no
    identity still advertises ``enabled_guardrail_kinds``, so a policy with a
    per-user cap fails closed against it - the guardrail cannot be resolved, and
    every provider attempt is refused rather than silently uncapped.
    """

    context = attach_budget_actor(principal=principal, context=context)
    contributor = get_budget_guardrail_identity_contributor()
    if contributor is None:
        user_id = principal.user_id or (principal.subject if principal.principal_type == "user" else None)
        identity = (
            BudgetGuardrailIdentity.resolved(
                context.funder_subject,
                user_id=user_id,
                source_version="agentflow-core/v1",
            )
            if user_id
            else BudgetGuardrailIdentity.resolved_empty(
                context.funder_subject,
                source_version="agentflow-core/v1",
            )
        )
    else:
        identity = await contributor(principal=principal, budget_context=context)
        if not isinstance(identity, BudgetGuardrailIdentity):
            raise TypeError("budget guardrail-identity contributor must return BudgetGuardrailIdentity")
    if identity.primary_subject.identity_key != context.funder_subject.identity_key:
        raise ExtensionContributionError("budget guardrail identity is bound to a different primary subject")
    return context.model_copy(update={"guardrail_identity": identity})


async def resolve_budget_context(
    *,
    principal: AuthPrincipal,
    tenant_name: str,
    scope_path: ScopePath | None,
) -> BudgetContext:
    """Compose primary identity with one trusted, primary-bound guardrail identity."""

    context = await resolve_budget_primary_context(
        principal=principal,
        tenant_name=tenant_name,
        scope_path=scope_path,
    )
    return await attach_budget_guardrail_identity(principal=principal, context=context)


async def resolve_budget_reporting_entitlement(
    *,
    principal: AuthPrincipal,
    tenant_name: str,
    scope_path: ScopePath | None,
    budget_context: BudgetContext,
) -> BudgetReportingEntitlement:
    """Resolve current report visibility without trusting historical lineage."""

    provider = get_budget_reporting_entitlement_provider()
    if provider is None:
        return BudgetReportingEntitlement.all_history()
    entitlement = await provider(
        principal=principal,
        tenant_name=tenant_name,
        scope_path=scope_path,
        budget_context=budget_context,
    )
    if not isinstance(entitlement, BudgetReportingEntitlement):
        raise TypeError("budget reporting-entitlement provider must return BudgetReportingEntitlement")
    return entitlement


async def resolve_budget_reporting_subject_labels(
    *,
    principal: AuthPrincipal,
    tenant_name: str,
    budget_context: BudgetContext,
    subjects: tuple[BudgetSubject, ...],
) -> tuple[BudgetSubject, ...]:
    """Resolve current display labels without changing immutable report identity."""

    provider = get_budget_reporting_subject_label_provider()
    if provider is None or not subjects:
        return subjects
    labeled = await provider(
        principal=principal,
        tenant_name=tenant_name,
        budget_context=budget_context,
        subjects=subjects,
    )
    if not isinstance(labeled, tuple) or any(not isinstance(subject, BudgetSubject) for subject in labeled):
        raise TypeError("budget reporting-subject label provider must return a tuple of BudgetSubject values")
    expected = {subject.identity_key for subject in subjects}
    actual = {subject.identity_key for subject in labeled}
    if len(labeled) != len(subjects) or actual != expected:
        raise ExtensionContributionError("budget reporting-subject labels must preserve every requested identity")
    return labeled


__all__ = [
    "attach_budget_actor",
    "attach_budget_guardrail_identity",
    "resolve_budget_context",
    "resolve_budget_primary_context",
    "resolve_budget_reporting_entitlement",
    "resolve_budget_reporting_subject_labels",
    "resolve_scoped_budget_funding",
    "snapshot_budget_policy_defaults",
    "validate_scoped_budget_definition",
]
