"""Typed, single-owner budget contributions for configured extensions."""

from __future__ import annotations

from dataclasses import dataclass, field, fields, replace
from datetime import date
from decimal import Decimal
import inspect
import re
import threading
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentflow_core.budget.policy import BudgetPolicyDocument
from agentflow_core.content_sources.registry import registering_report
from agentflow_core.exceptions import ExtensionContributionError
from agentflow_core.plugins.budget_context import BudgetContext, BudgetGuardrailIdentity, BudgetSubject
from agentflow_core.plugins.contracts import AuthPrincipal, ScopePath, ScopeRef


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
    attribution_subjects: tuple[BudgetSubject, ...] = Field(default=(), max_length=10_000)
    required_lineage_subject: BudgetSubject | None = None
    conversation_scope_partition_keys: tuple[str, ...] = Field(default=(), max_length=10_000)

    model_config = ConfigDict(extra="forbid", frozen=True)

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
            attribution_subjects=subjects,
            required_lineage_subject=required_lineage_subject,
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


@dataclass(slots=True)
class BudgetContributionState:
    """Every budget contribution the process holds."""

    scoped_cache_dates: dict[str, date] = field(default_factory=dict)
    primary_context_provider: BudgetPrimaryContextProvider | None = None
    guardrail_identity_contributor: BudgetGuardrailIdentityContributor | None = None
    reporting_entitlement_provider: BudgetReportingEntitlementProvider | None = None
    reporting_subject_label_provider: BudgetReportingSubjectLabelProvider | None = None
    policy_template_defaults: dict[str, BudgetPolicyDocument] = field(default_factory=dict)
    scoped_budget_validators: dict[str, ScopedBudgetDefinitionValidator] = field(default_factory=dict)
    scoped_budget_funding_resolvers: dict[str, ScopedBudgetFundingResolver] = field(default_factory=dict)

    def restore(self, snapshot: BudgetContributionState) -> None:
        """Make this state equal to ``snapshot`` in place, sharing no containers with it."""
        restored = snapshot.copy()
        for item in fields(self):
            setattr(self, item.name, getattr(restored, item.name))

    def copy(self) -> BudgetContributionState:
        return replace(
            self,
            scoped_cache_dates=dict(self.scoped_cache_dates),
            policy_template_defaults=dict(self.policy_template_defaults),
            scoped_budget_validators=dict(self.scoped_budget_validators),
            scoped_budget_funding_resolvers=dict(self.scoped_budget_funding_resolvers),
        )


_state = BudgetContributionState()
_lock = threading.RLock()


def snapshot_budget_contributions() -> BudgetContributionState:
    with _lock:
        return _state.copy()


def restore_budget_contributions(snapshot: BudgetContributionState) -> None:
    with _lock:
        _state.restore(snapshot)


def _register_single_owner(field_name: str, contribution_name: str, provider: object) -> None:
    if not callable(provider):
        raise ExtensionContributionError(f"{contribution_name} must be callable")
    with _lock:
        if getattr(_state, field_name) is not None:
            raise ExtensionContributionError(f"{contribution_name} is already registered")
        setattr(_state, field_name, provider)


def _register_for_provider(field_name: str, contribution_name: str, provider_id: str, contribution: object) -> None:
    if not isinstance(provider_id, str) or not provider_id or provider_id != provider_id.strip():
        raise ExtensionContributionError(f"{contribution_name} provider ID must be a non-empty exact string")
    if (
        not callable(contribution)
        or inspect.iscoroutinefunction(contribution)
        or inspect.iscoroutinefunction(contribution.__call__)
    ):
        raise ExtensionContributionError(f"{contribution_name} must be a synchronous callable")
    with _lock:
        registrations = getattr(_state, field_name)
        if provider_id in registrations:
            raise ExtensionContributionError(f"{contribution_name} for provider {provider_id!r} is already registered")
        registrations[provider_id] = contribution


def register_scoped_budget_funding_resolver(provider_id: str, resolver: ScopedBudgetFundingResolver) -> None:
    _register_for_provider("scoped_budget_funding_resolvers", "budget funding resolver", provider_id, resolver)


def register_scoped_budget_definition_validator(provider_id: str, validator: ScopedBudgetDefinitionValidator) -> None:
    """The scope owner defines the budget fields its identity resolver accepts."""

    _register_for_provider("scoped_budget_validators", "budget definition validator", provider_id, validator)


def register_scoped_cache_coverage(provider_id: str, *, recorded_since: date) -> None:
    """Declare the first complete UTC day of tenant-attributed lineage for a scope provider."""
    if type(provider_id) is not str or not provider_id or provider_id.strip() != provider_id:
        raise ExtensionContributionError("Scoped cache coverage requires an exact provider ID")
    if type(recorded_since) is not date:
        raise ExtensionContributionError("recorded_since must be a date")
    with _lock:
        if provider_id in _state.scoped_cache_dates:
            raise ExtensionContributionError(f"Scoped cache coverage already registered for {provider_id!r}")
        _state.scoped_cache_dates[provider_id] = recorded_since
        if (report := registering_report.get()) is not None:
            report.add("scoped cache declaration", provider_id)


def scoped_cache_recorded_since(provider_id: str) -> date | None:
    with _lock:
        return _state.scoped_cache_dates.get(provider_id)


def register_budget_primary_context_provider(provider: BudgetPrimaryContextProvider) -> None:
    _register_single_owner("primary_context_provider", "budget primary-context provider", provider)


def register_budget_guardrail_identity_contributor(provider: BudgetGuardrailIdentityContributor) -> None:
    _register_single_owner("guardrail_identity_contributor", "budget guardrail-identity contributor", provider)


def register_budget_reporting_entitlement_provider(provider: BudgetReportingEntitlementProvider) -> None:
    _register_single_owner("reporting_entitlement_provider", "budget reporting-entitlement provider", provider)


def register_budget_reporting_subject_label_provider(provider: BudgetReportingSubjectLabelProvider) -> None:
    _register_single_owner("reporting_subject_label_provider", "budget reporting-subject label provider", provider)


def register_budget_policy_template_default(template_id: str, document: BudgetPolicyDocument) -> None:
    """Register one portable initial policy without creating customer tables."""

    if (
        not isinstance(template_id, str)
        or not template_id
        or template_id != template_id.strip()
        or len(template_id) > 128
    ):
        raise ExtensionContributionError("budget policy template ID must be normalized and at most 128 characters")
    if not isinstance(document, BudgetPolicyDocument):
        raise ExtensionContributionError("budget policy template default must be BudgetPolicyDocument")
    with _lock:
        if template_id in _state.policy_template_defaults:
            raise ExtensionContributionError(f"budget policy template {template_id!r} already has a default")
        _state.policy_template_defaults[template_id] = document


def get_budget_primary_context_provider() -> BudgetPrimaryContextProvider | None:
    with _lock:
        return _state.primary_context_provider


def get_budget_guardrail_identity_contributor() -> BudgetGuardrailIdentityContributor | None:
    with _lock:
        return _state.guardrail_identity_contributor


def get_budget_reporting_entitlement_provider() -> BudgetReportingEntitlementProvider | None:
    with _lock:
        return _state.reporting_entitlement_provider


def get_budget_reporting_subject_label_provider() -> BudgetReportingSubjectLabelProvider | None:
    with _lock:
        return _state.reporting_subject_label_provider


def get_scoped_budget_funding_resolver(provider_id: str) -> ScopedBudgetFundingResolver | None:
    with _lock:
        return _state.scoped_budget_funding_resolvers.get(provider_id)


def get_scoped_budget_definition_validator(provider_id: str) -> ScopedBudgetDefinitionValidator | None:
    with _lock:
        return _state.scoped_budget_validators.get(provider_id)


def get_budget_policy_template_defaults() -> dict[str, BudgetPolicyDocument]:
    with _lock:
        return dict(_state.policy_template_defaults)


def get_budget_policy_template_default(template_id: str) -> BudgetPolicyDocument | None:
    with _lock:
        return _state.policy_template_defaults.get(template_id)


__all__ = [
    "ScopedBudgetFundingDefinition",
    "ScopedBudgetFundingResolver",
    "register_scoped_budget_funding_resolver",
    "ScopedBudgetDefinitionValidator",
    "register_scoped_budget_definition_validator",
    "BudgetContributionState",
    "BudgetGuardrailIdentityContributor",
    "BudgetPrimaryContextProvider",
    "BudgetReportingEntitlement",
    "BudgetReportingEntitlementProvider",
    "BudgetReportingSubjectLabelProvider",
    "get_budget_guardrail_identity_contributor",
    "get_budget_policy_template_default",
    "get_budget_policy_template_defaults",
    "get_budget_primary_context_provider",
    "get_budget_reporting_entitlement_provider",
    "get_budget_reporting_subject_label_provider",
    "get_scoped_budget_definition_validator",
    "get_scoped_budget_funding_resolver",
    "register_budget_guardrail_identity_contributor",
    "register_budget_policy_template_default",
    "register_budget_primary_context_provider",
    "register_budget_reporting_entitlement_provider",
    "register_budget_reporting_subject_label_provider",
    "restore_budget_contributions",
    "register_scoped_cache_coverage",
    "scoped_cache_recorded_since",
    "snapshot_budget_contributions",
]
