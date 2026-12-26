"""Immutable budget context models shared by core and extension providers."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.utils.principal_ref import is_chat_bot_principal
from agentflow_core.utils.usd import usd_units
from agentflow_core.utils.validation import is_unpadded_str, trimmed_str_or_none

_MONEY_QUANTUM = Decimal("0.00000001")


def _non_empty(value: str, *, field_name: str) -> str:
    trimmed = trimmed_str_or_none(value)
    if trimmed is None:
        raise ValueError(f"{field_name} must be a non-empty string")
    return trimmed


class RunBudget(BaseModel):
    """The cap a run's provider calls are admitted against, captured on each attempt."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str = Field(min_length=1, strict=True)
    cap_usd: Decimal
    enforced: bool = Field(default=True, description="Historical snapshot flag. All calls now reserve against the cap.")

    @field_validator("run_id")
    @classmethod
    def exact_run_id(cls, value: str) -> str:
        if not is_unpadded_str(value):
            raise ValueError("run_id must be unpadded")
        return value

    @field_validator("cap_usd")
    @classmethod
    def exact_positive_cap(cls, value: Decimal) -> Decimal:
        if usd_units(value) == 0:
            raise ValueError("A run cap must be a positive USD amount")
        return value


class BudgetSubject(BaseModel):
    """Stable opaque identity for one independently enforced budget partition."""

    provider: str = Field(min_length=1, max_length=128)
    subject_type: str = Field(alias="subjectType", min_length=1, max_length=128)
    subject_id: str = Field(alias="subjectId", min_length=1, max_length=512)
    display_name: str | None = Field(default=None, alias="displayName", max_length=255)

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    @field_validator("provider", "subject_type", "subject_id")
    @classmethod
    def _required_text(cls, value: str, info) -> str:
        return _non_empty(value, field_name=info.field_name)

    @field_validator("display_name")
    @classmethod
    def _optional_display_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _non_empty(value, field_name="display_name")

    @property
    def identity_key(self) -> tuple[str, str, str]:
        """Return the canonical identity without mutable presentation metadata."""

        return (self.provider, self.subject_type, self.subject_id)


class BudgetLineageRef(BudgetSubject):
    """Call-time reporting ancestor retained without provider-specific semantics."""


class BudgetGuardrailResolutionStatus(StrEnum):
    """Trust state for optional user/team guardrail identity."""

    RESOLVED = "resolved"
    RESOLVED_EMPTY = "resolved_empty"
    UNAVAILABLE = "unavailable"
    OVER_K = "over_k"


class BudgetGuardrailIdentity(BaseModel):
    """Bounded identity snapshotted within one primary budget subject."""

    status: BudgetGuardrailResolutionStatus
    primary_subject: BudgetSubject = Field(alias="primarySubject")
    user_id: str | None = Field(default=None, alias="userId", max_length=512)
    team_ids: tuple[str, ...] = Field(default=(), alias="teamIds", max_length=32)
    source_version: str | None = Field(default=None, alias="sourceVersion", max_length=128)

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    @field_validator("user_id", "source_version")
    @classmethod
    def _optional_identity_text(cls, value: str | None, info) -> str | None:
        if value is None:
            return None
        return _non_empty(value, field_name=info.field_name)

    @field_validator("team_ids")
    @classmethod
    def _normalized_teams(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        normalized = tuple(_non_empty(team_id, field_name="team_ids") for team_id in value)
        if normalized != tuple(sorted(set(normalized))):
            raise ValueError("team_ids must be sorted and unique")
        return normalized

    @model_validator(mode="after")
    def _validate_resolution(self) -> BudgetGuardrailIdentity:
        has_identity = self.user_id is not None or bool(self.team_ids)
        if self.status is not BudgetGuardrailResolutionStatus.RESOLVED and has_identity:
            raise ValueError("only resolved guardrail identity may contain user or team ids")
        if (
            self.status
            in {
                BudgetGuardrailResolutionStatus.RESOLVED,
                BudgetGuardrailResolutionStatus.RESOLVED_EMPTY,
            }
            and self.source_version is None
        ):
            raise ValueError("resolved guardrail identity requires source_version")
        return self

    @classmethod
    def resolved(
        cls,
        primary_subject: BudgetSubject,
        *,
        source_version: str,
        user_id: str | None = None,
        team_ids: tuple[str, ...] = (),
    ) -> BudgetGuardrailIdentity:
        return cls(
            status=BudgetGuardrailResolutionStatus.RESOLVED,
            primarySubject=primary_subject,
            userId=user_id,
            teamIds=team_ids,
            sourceVersion=source_version,
        )

    @classmethod
    def resolved_empty(
        cls,
        primary_subject: BudgetSubject,
        *,
        source_version: str,
    ) -> BudgetGuardrailIdentity:
        return cls(
            status=BudgetGuardrailResolutionStatus.RESOLVED_EMPTY,
            primarySubject=primary_subject,
            sourceVersion=source_version,
        )

    @classmethod
    def unavailable(cls, primary_subject: BudgetSubject) -> BudgetGuardrailIdentity:
        return cls(status=BudgetGuardrailResolutionStatus.UNAVAILABLE, primarySubject=primary_subject)


class BudgetContext(BaseModel):
    """Trusted immutable funding, actor, and attribution snapshot for one operation.

    ``funder_subject`` is the one and only subject whose balance admits the
    operation.  ``actor_subject`` identifies who initiated it, while
    ``attribution_subject`` identifies the business scope that receives the
    usage.  Those identities are deliberately independent: for example, a
    child account may be attributed to itself while consuming its parent's pool.

    ``primarySubject`` remains a read-only input alias for runtime snapshots
    created before the one-funder contract was named explicitly.  New
    snapshots always serialize ``funderSubject``.
    """

    provider: str = Field(min_length=1, max_length=128)
    charged_principal_id: str | None = Field(
        default=None, alias="chargedPrincipalId", max_length=512, exclude_if=lambda value: value is None
    )
    funder_subject: BudgetSubject = Field(alias="funderSubject")
    actor_subject: BudgetSubject | None = Field(default=None, alias="actorSubject")
    attribution_subject: BudgetSubject | None = Field(default=None, alias="attributionSubject")
    policy_template_id: str = Field(default="default", alias="policyTemplateId", min_length=1, max_length=128)
    override_path: tuple[ScopeRef, ...] = Field(default=(), alias="overridePath", max_length=32)
    allowance_override_scope: ScopeRef | None = Field(default=None, alias="allowanceOverrideScope")
    allowance_override_usd: Decimal | None = Field(
        default=None,
        alias="allowanceOverrideUsd",
        ge=0,
        allow_inf_nan=False,
    )
    allowance_source_version: str | None = Field(
        default=None,
        alias="allowanceSourceVersion",
        max_length=128,
    )
    reporting_lineage: tuple[BudgetLineageRef, ...] = Field(default=(), alias="reportingLineage", max_length=32)
    guardrail_identity: BudgetGuardrailIdentity | None = Field(default=None, alias="guardrailIdentity")
    enabled_guardrail_kinds: tuple[str, ...] = Field(
        default=("team", "user"), alias="enabledGuardrailKinds", max_length=8
    )

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    @field_validator("charged_principal_id")
    @classmethod
    def _charged_principal(cls, value: str | None) -> str | None:
        if value is None:
            return None

        if not is_chat_bot_principal(value):
            raise ValueError("An explicit charged principal must identify a chat bot")
        return value

    @model_validator(mode="before")
    @classmethod
    def _normalize_wire_scope_refs(cls, value: Any) -> Any:
        if not isinstance(value, Mapping):
            return value
        normalized = dict(value)
        funder_keys = tuple(
            key for key in ("funderSubject", "funder_subject", "primarySubject", "primary_subject") if key in normalized
        )
        if not funder_keys:
            return normalized
        canonical_funder = normalized[funder_keys[0]]
        if any(normalized[key] != canonical_funder for key in funder_keys[1:]):
            raise ValueError("budget context cannot contain multiple funder subjects")
        for key in funder_keys:
            normalized.pop(key)
        normalized["funderSubject"] = canonical_funder
        for key in ("overridePath", "override_path"):
            raw_path = normalized.get(key)
            if not isinstance(raw_path, Sequence) or isinstance(raw_path, (str, bytes)):
                continue
            normalized[key] = tuple(cls._normalize_scope_ref(raw_ref) for raw_ref in raw_path)
        for key in ("allowanceOverrideScope", "allowance_override_scope"):
            if key in normalized:
                normalized[key] = cls._normalize_scope_ref(normalized[key])
        return normalized

    @staticmethod
    def _normalize_scope_ref(raw_ref: object) -> object:
        if not isinstance(raw_ref, Mapping):
            return raw_ref
        normalized = dict(raw_ref)
        if "scopeType" in normalized:
            normalized["scope_type"] = normalized.pop("scopeType")
        if "scopeId" in normalized:
            normalized["scope_id"] = normalized.pop("scopeId")
        return normalized

    @field_validator("provider", "policy_template_id")
    @classmethod
    def _required_context_text(cls, value: str, info) -> str:
        return _non_empty(value, field_name=info.field_name)

    @field_validator("allowance_override_usd")
    @classmethod
    def _exact_allowance_override(cls, value: Decimal | None) -> Decimal | None:
        if value is None:
            return None
        return value.quantize(_MONEY_QUANTUM)

    @field_validator("allowance_source_version")
    @classmethod
    def _optional_source_version(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _non_empty(value, field_name="allowance_source_version")

    @field_validator("enabled_guardrail_kinds")
    @classmethod
    def _guardrail_kinds(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if value != tuple(sorted(set(value))) or any(kind not in {"team", "user"} for kind in value):
            raise ValueError("enabled_guardrail_kinds must be sorted unique user/team values")
        return value

    @model_validator(mode="after")
    def _validate_paths(self) -> BudgetContext:
        if self.funder_subject.provider != self.provider:
            raise ValueError("funder_subject.provider must match the budget context provider")
        if self.attribution_subject is not None and self.attribution_subject.provider != self.provider:
            raise ValueError("attribution_subject.provider must match the budget context provider")
        if any(ref.provider != self.provider for ref in self.override_path):
            raise ValueError("override_path must use the budget context provider")
        if self.allowance_override_scope is not None:
            if self.allowance_override_scope.provider != self.provider:
                raise ValueError("allowance_override_scope must use the budget context provider")
            if self.allowance_override_scope not in self.override_path:
                raise ValueError("allowance_override_scope must be present in override_path")
        has_allowance_override = self.allowance_override_usd is not None
        if has_allowance_override != (self.allowance_override_scope is not None):
            raise ValueError("allowance_override_usd and allowance_override_scope must be provided together")
        if has_allowance_override != (self.allowance_source_version is not None):
            raise ValueError("allowance_override_usd and allowance_source_version must be provided together")
        if (
            self.guardrail_identity is not None
            and self.guardrail_identity.primary_subject.identity_key != self.funder_subject.identity_key
        ):
            raise ValueError("guardrail_identity must be bound to the funder subject")
        lineage_keys = [entry.identity_key for entry in self.reporting_lineage]
        if len(lineage_keys) != len(set(lineage_keys)):
            raise ValueError("reporting_lineage entries must be unique")
        return self

    @property
    def effective_attribution_subject(self) -> BudgetSubject:
        return self.attribution_subject or self.funder_subject

    @property
    def primary_subject(self) -> BudgetSubject:
        """Compatibility accessor for code being migrated to ``funder_subject``."""

        return self.funder_subject


_current_budget_context: ContextVar[BudgetContext | None] = ContextVar("agentflow_budget_context", default=None)


def get_current_budget_context() -> BudgetContext | None:
    """Return the immutable context bound to the active queued operation."""

    return _current_budget_context.get()


@contextmanager
def budget_context_scope(context: BudgetContext | None) -> Iterator[None]:
    """Bind and reliably restore budget attribution for nested model calls."""

    token = _current_budget_context.set(context)
    try:
        yield
    finally:
        _current_budget_context.reset(token)


__all__ = [
    "RunBudget",
    "BudgetContext",
    "BudgetGuardrailIdentity",
    "BudgetGuardrailResolutionStatus",
    "BudgetLineageRef",
    "BudgetSubject",
    "budget_context_scope",
    "get_current_budget_context",
]
