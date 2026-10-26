"""Typed, single-owner budget contributions for configured extensions."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import inspect
import re
import threading
from typing import Generic, Literal, Protocol, TypeVar

from pydantic import BaseModel, ConfigDict, Field, model_validator

from framework.budget.context import BudgetContext, BudgetGuardrailIdentity, BudgetSubject
from framework.budget.policy import BudgetPolicyDocument
from framework.budget.providers import tenant_budget_context
from framework.extensions.contributions import ExtensionContributionError
from framework.plugins.contracts import AuthPrincipal, ScopePath, ScopeRef


class BudgetPrimaryContextProvider(Protocol):
    async def __call__(
        self,
        *,
        principal: AuthPrincipal,
        tenant_name: str,
        scope_path: ScopePath | None,
    ) -> BudgetContext | None: ...


class ScopedBudgetDefinitionValidator(Protocol):
    def __call__(self, *, scope_type: str, document: dict[str, object]) -> None: ...


@dataclass(frozen=True, slots=True)
class ScopedBudgetFundingDefinition:
    """Pure scope-owner mapping; core never interprets a provider's budget JSON.

    Subjects name only funders whose cap is owned by this exact scope. This is
    not a descendant reporting list. None removes the local cap override.
    """

    subjects: tuple[BudgetSubject, ...]
    policy_template_id: str
    allowance_override_usd: Decimal | None


class ScopedBudgetFundingResolver(Protocol):
    def __call__(self, *, scope: ScopeRef, document: dict[str, object]) -> ScopedBudgetFundingDefinition: ...


class BudgetGuardrailIdentityContributor(Protocol):
    async def __call__(
        self,
        *,
        principal: AuthPrincipal,
        budget_context: BudgetContext,
    ) -> BudgetGuardrailIdentity: ...


class BudgetReportingEntitlement(BaseModel):
    """Provider-owned authorization for ledger rows and operational chats.

    Conversation partitions include empty chats that have no ledger event.
    Providers supply the complete authorized set, including descendants.
    """

    mode: Literal["all", "attribution_subjects"] = "all"
    attribution_subjects: tuple[BudgetSubject, ...] = Field(default=(), alias="attributionSubjects", max_length=10_000)
    required_lineage_subject: BudgetSubject | None = Field(default=None, alias="requiredLineageSubject")
    conversation_scope_partition_keys: tuple[str, ...] = Field(default=(), max_length=10_000)

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    @model_validator(mode="after")
    def _validate_mode(self) -> BudgetReportingEntitlement:
        if self.mode == "all" and (
            self.attribution_subjects
            or self.required_lineage_subject is not None
            or self.conversation_scope_partition_keys
        ):
            raise ValueError("unrestricted reporting entitlement cannot contain filters")
        if self.mode == "attribution_subjects" and not self.attribution_subjects:
            raise ValueError("filtered reporting entitlement requires attribution subjects")
        identities = {subject.identity_key for subject in self.attribution_subjects}
        if len(identities) != len(self.attribution_subjects):
            raise ValueError("reporting entitlement subjects must be unique")
        if any(
            re.fullmatch(r"scope:v1:sha256:[0-9a-f]{64}", key) is None for key in self.conversation_scope_partition_keys
        ):
            raise ValueError("reporting conversation partitions must be canonical scope keys")
        return self

    @classmethod
    def all_history(cls) -> BudgetReportingEntitlement:
        return cls(mode="all")

    @classmethod
    def for_attribution_subjects(
        cls,
        subjects: tuple[BudgetSubject, ...],
        *,
        required_lineage_subject: BudgetSubject | None = None,
        conversation_scope_partition_keys: tuple[str, ...] = (),
    ) -> BudgetReportingEntitlement:
        return cls(
            mode="attribution_subjects",
            attributionSubjects=subjects,
            requiredLineageSubject=required_lineage_subject,
            conversation_scope_partition_keys=conversation_scope_partition_keys,
        )


class BudgetReportingEntitlementProvider(Protocol):
    async def __call__(
        self,
        *,
        principal: AuthPrincipal,
        tenant_name: str,
        scope_path: ScopePath | None,
        budget_context: BudgetContext,
    ) -> BudgetReportingEntitlement: ...


class BudgetReportingSubjectLabelProvider(Protocol):
    async def __call__(
        self,
        *,
        principal: AuthPrincipal,
        tenant_name: str,
        budget_context: BudgetContext,
        subjects: tuple[BudgetSubject, ...],
    ) -> tuple[BudgetSubject, ...]: ...


_ProviderT = TypeVar("_ProviderT")


class _SingleOwnerRegistry(Generic[_ProviderT]):
    def __init__(self, *, contribution_name: str) -> None:
        self._contribution_name = contribution_name
        self._provider: _ProviderT | None = None
        self._lock = threading.RLock()

    def register(self, provider: _ProviderT) -> None:
        if not callable(provider):
            raise ExtensionContributionError(f"{self._contribution_name} must be callable")
        with self._lock:
            if self._provider is provider:
                return
            if self._provider is not None:
                raise ExtensionContributionError(f"{self._contribution_name} is already registered")
            self._provider = provider

    def get(self) -> _ProviderT | None:
        with self._lock:
            return self._provider

    def snapshot(self) -> _ProviderT | None:
        return self.get()

    def restore(self, provider: _ProviderT | None) -> None:
        with self._lock:
            self._provider = provider


budget_primary_context_provider_registry = _SingleOwnerRegistry[BudgetPrimaryContextProvider](
    contribution_name="budget primary-context provider"
)
budget_guardrail_identity_contributor_registry = _SingleOwnerRegistry[BudgetGuardrailIdentityContributor](
    contribution_name="budget guardrail-identity contributor"
)
budget_reporting_entitlement_provider_registry = _SingleOwnerRegistry[BudgetReportingEntitlementProvider](
    contribution_name="budget reporting-entitlement provider"
)
budget_reporting_subject_label_provider_registry = _SingleOwnerRegistry[BudgetReportingSubjectLabelProvider](
    contribution_name="budget reporting-subject label provider"
)

_policy_template_defaults: dict[str, BudgetPolicyDocument] = {}
_policy_template_defaults_lock = threading.RLock()
_scoped_budget_validators: dict[str, ScopedBudgetDefinitionValidator] = {}
_scoped_budget_funding_resolvers: dict[str, ScopedBudgetFundingResolver] = {}


@dataclass(frozen=True, slots=True)
class BudgetContributionSnapshot:
    primary_context_provider: BudgetPrimaryContextProvider | None
    guardrail_identity_contributor: BudgetGuardrailIdentityContributor | None
    reporting_entitlement_provider: BudgetReportingEntitlementProvider | None
    reporting_subject_label_provider: BudgetReportingSubjectLabelProvider | None
    policy_template_defaults: tuple[tuple[str, BudgetPolicyDocument], ...]
    scoped_budget_validators: tuple[tuple[str, ScopedBudgetDefinitionValidator], ...] = ()
    scoped_budget_funding_resolvers: tuple[tuple[str, ScopedBudgetFundingResolver], ...] = ()


def snapshot_budget_contributions() -> BudgetContributionSnapshot:
    with _policy_template_defaults_lock:
        defaults = tuple(sorted(_policy_template_defaults.items()))
        validators = tuple(sorted(_scoped_budget_validators.items()))
        funding_resolvers = tuple(sorted(_scoped_budget_funding_resolvers.items()))
    return BudgetContributionSnapshot(
        primary_context_provider=budget_primary_context_provider_registry.snapshot(),
        guardrail_identity_contributor=budget_guardrail_identity_contributor_registry.snapshot(),
        reporting_entitlement_provider=budget_reporting_entitlement_provider_registry.snapshot(),
        reporting_subject_label_provider=budget_reporting_subject_label_provider_registry.snapshot(),
        policy_template_defaults=defaults,
        scoped_budget_validators=validators,
        scoped_budget_funding_resolvers=funding_resolvers,
    )


def restore_budget_contributions(snapshot: BudgetContributionSnapshot) -> None:
    budget_primary_context_provider_registry.restore(snapshot.primary_context_provider)
    budget_guardrail_identity_contributor_registry.restore(snapshot.guardrail_identity_contributor)
    budget_reporting_entitlement_provider_registry.restore(snapshot.reporting_entitlement_provider)
    budget_reporting_subject_label_provider_registry.restore(snapshot.reporting_subject_label_provider)
    with _policy_template_defaults_lock:
        _policy_template_defaults.clear()
        _policy_template_defaults.update(snapshot.policy_template_defaults)
        _scoped_budget_validators.clear()
        _scoped_budget_validators.update(snapshot.scoped_budget_validators)
        _scoped_budget_funding_resolvers.clear()
        _scoped_budget_funding_resolvers.update(snapshot.scoped_budget_funding_resolvers)


def register_scoped_budget_funding_resolver(provider_id: str, resolver: ScopedBudgetFundingResolver) -> None:
    if not isinstance(provider_id, str) or not provider_id or provider_id != provider_id.strip():
        raise ExtensionContributionError("budget funding provider ID must be a non-empty exact string")
    if (
        not callable(resolver)
        or inspect.iscoroutinefunction(resolver)
        or inspect.iscoroutinefunction(resolver.__call__)
    ):
        raise ExtensionContributionError("budget funding resolver must be synchronous")
    with _policy_template_defaults_lock:
        existing = _scoped_budget_funding_resolvers.get(provider_id)
        if existing is not None and existing is not resolver:
            raise ExtensionContributionError("budget funding resolver is already registered")
        _scoped_budget_funding_resolvers[provider_id] = resolver


def resolve_scoped_budget_funding(*, scope: ScopeRef, document: dict[str, object]) -> ScopedBudgetFundingDefinition:
    from framework.budget.funder_authority import usd_units

    with _policy_template_defaults_lock:
        resolver = _scoped_budget_funding_resolvers.get(scope.provider)
    if resolver is None:
        raise ValueError(f"Provider {scope.provider!r} has no registered budget funding resolver")
    result = resolver(scope=scope, document=document)
    if not isinstance(result, ScopedBudgetFundingDefinition):
        if inspect.iscoroutine(result):
            result.close()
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


def register_scoped_budget_definition_validator(provider_id: str, validator: ScopedBudgetDefinitionValidator) -> None:
    """The scope owner defines the budget fields its identity resolver accepts."""

    if not isinstance(provider_id, str) or not provider_id or provider_id != provider_id.strip():
        raise ExtensionContributionError("budget definition provider ID must be a non-empty exact string")
    if not callable(validator):
        raise ExtensionContributionError("budget definition validator must be callable")
    if inspect.iscoroutinefunction(validator) or inspect.iscoroutinefunction(validator.__call__):
        raise ExtensionContributionError("budget definition validator must be synchronous")
    with _policy_template_defaults_lock:
        existing = _scoped_budget_validators.get(provider_id)
        if existing is not None and existing is not validator:
            raise ExtensionContributionError("budget definition validator is already registered")
        _scoped_budget_validators[provider_id] = validator


def validate_scoped_budget_definition(*, provider: str, scope_type: str, document: dict[str, object]) -> None:
    """Fail closed for an unowned definition; clearing overrides remains possible."""

    if not isinstance(document, dict):
        raise ValueError("scoped budget definition must be an object")
    if not document:
        return
    with _policy_template_defaults_lock:
        validator = _scoped_budget_validators.get(provider)
    if validator is None:
        raise ValueError(f"Provider {provider!r} has no registered budget definition validator")
    result = validator(scope_type=scope_type, document=document)
    if result is not None:
        if inspect.iscoroutine(result):
            result.close()
        raise ValueError("budget definition validator must return None or raise a validation error")


def register_budget_primary_context_provider(provider: BudgetPrimaryContextProvider) -> None:
    budget_primary_context_provider_registry.register(provider)


def register_budget_guardrail_identity_contributor(provider: BudgetGuardrailIdentityContributor) -> None:
    budget_guardrail_identity_contributor_registry.register(provider)


def register_budget_reporting_entitlement_provider(provider: BudgetReportingEntitlementProvider) -> None:
    budget_reporting_entitlement_provider_registry.register(provider)


def register_budget_reporting_subject_label_provider(provider: BudgetReportingSubjectLabelProvider) -> None:
    budget_reporting_subject_label_provider_registry.register(provider)


def register_budget_policy_template_default(template_id: str, document: BudgetPolicyDocument) -> None:
    """Register one portable initial policy without creating customer tables."""

    if not template_id or template_id != template_id.strip() or len(template_id) > 128:
        raise ExtensionContributionError("budget policy template ID must be normalized and at most 128 characters")
    if not isinstance(document, BudgetPolicyDocument):
        raise TypeError("budget policy template default must be BudgetPolicyDocument")
    with _policy_template_defaults_lock:
        existing = _policy_template_defaults.get(template_id)
        if existing is not None and existing != document:
            raise ExtensionContributionError(f"budget policy template {template_id!r} already has a different default")
        _policy_template_defaults[template_id] = document


def _authenticated_actor_subject(*, principal: AuthPrincipal) -> BudgetSubject:
    """Project one verified principal into the immutable budget snapshot."""

    actor_id = getattr(principal, "user_id", None) or getattr(principal, "subject", None)
    if not isinstance(actor_id, str) or not actor_id:
        raise ExtensionContributionError("authenticated principal has no stable budget actor identity")
    actor_provider = getattr(principal, "provider", None)
    if not isinstance(actor_provider, str) or not actor_provider:
        identity = getattr(principal, "identity", None)
        actor_provider = getattr(identity, "provider", None)
    if not isinstance(actor_provider, str) or not actor_provider:
        raise ExtensionContributionError("authenticated principal has no stable budget actor provider")
    display_name = getattr(principal, "display_name", None) or getattr(principal, "name", None)
    return BudgetSubject(
        provider=actor_provider,
        subjectType=principal.principal_type,
        subjectId=actor_id,
        displayName=display_name,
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
    from framework.budget.policy_store import registered_budget_policy_default

    with _policy_template_defaults_lock:
        defaults = dict(_policy_template_defaults)
    if budget_primary_context_provider_registry.get() is None and "default" not in defaults:
        defaults["default"] = registered_budget_policy_default("default")
    return tuple(
        (template_id, BudgetPolicyDocument.model_validate(document.model_dump()))
        for template_id, document in sorted(defaults.items())
    )


def get_budget_policy_template_default(template_id: str) -> BudgetPolicyDocument | None:
    with _policy_template_defaults_lock:
        return _policy_template_defaults.get(template_id)


async def resolve_budget_primary_context(
    *,
    principal: AuthPrincipal,
    tenant_name: str,
    scope_path: ScopePath | None,
) -> BudgetContext:
    """Resolve the configured primary context or the built-in tenant default."""

    provider = budget_primary_context_provider_registry.get()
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
    contributor = budget_guardrail_identity_contributor_registry.get()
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

    provider = budget_reporting_entitlement_provider_registry.get()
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

    provider = budget_reporting_subject_label_provider_registry.get()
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
    "ScopedBudgetFundingDefinition",
    "ScopedBudgetFundingResolver",
    "register_scoped_budget_funding_resolver",
    "resolve_scoped_budget_funding",
    "BudgetContributionSnapshot",
    "BudgetGuardrailIdentityContributor",
    "BudgetPrimaryContextProvider",
    "BudgetReportingEntitlement",
    "BudgetReportingEntitlementProvider",
    "BudgetReportingSubjectLabelProvider",
    "attach_budget_actor",
    "attach_budget_guardrail_identity",
    "budget_guardrail_identity_contributor_registry",
    "budget_primary_context_provider_registry",
    "budget_reporting_entitlement_provider_registry",
    "budget_reporting_subject_label_provider_registry",
    "get_budget_policy_template_default",
    "register_budget_guardrail_identity_contributor",
    "register_budget_policy_template_default",
    "register_budget_primary_context_provider",
    "register_budget_reporting_entitlement_provider",
    "register_budget_reporting_subject_label_provider",
    "resolve_budget_context",
    "resolve_budget_primary_context",
    "resolve_budget_reporting_entitlement",
    "resolve_budget_reporting_subject_labels",
    "restore_budget_contributions",
    "snapshot_budget_contributions",
    "snapshot_budget_policy_defaults",
]
