"""Canonical authenticated-principal contracts.

Principal IDs are derived only from verified authentication facts. The wire
format is deterministic and reversible::

    afp:v1:<kind>:<base64url(provider)>:<base64url(issuer)>:<base64url(subject)>

Base64url segments omit padding. Including kind and issuer prevents otherwise
valid equal subjects from colliding across trusted issuers or principal kinds.
"""

from __future__ import annotations

from base64 import urlsafe_b64decode, urlsafe_b64encode
from collections.abc import Mapping
from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator, model_validator

from framework.budget.context import BudgetContext
from framework.budget.run_budget import RunBudget

PrincipalKind = Literal["human", "service", "system"]

LOCAL_DEV_PROVIDER = "agentflow-dev"
LOCAL_DEV_ISSUER = "agentflow://local-development"
DEFAULT_LOCAL_DEV_SUBJECT = "dev|local-dev-user"


def _optional_profile_text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


def extract_standard_profile_name(claims: Mapping[str, Any]) -> str | None:
    """Extract canonical OIDC profile claims without provider-specific aliases."""
    first_name = _optional_profile_text(claims.get("given_name"))
    last_name = _optional_profile_text(claims.get("family_name"))
    name = (
        _optional_profile_text(claims.get("name"))
        or " ".join(part for part in (first_name, last_name) if part).strip()
        or None
    )
    return name


def _required_text(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{field_name} must be a non-empty string without padding")
    return value


def _segment(value: str) -> str:
    return urlsafe_b64encode(value.encode("utf-8")).decode("ascii").rstrip("=")


def _decode_segment(value: str) -> str:
    try:
        return urlsafe_b64decode(value + "=" * (-len(value) % 4)).decode("utf-8")
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("invalid canonical principal ID segment") from exc


def canonical_principal_id(*, provider: str, issuer: str, subject: str, kind: PrincipalKind) -> str:
    """Derive the durable principal key from verified identity facts."""
    provider = _required_text(provider, "provider")
    issuer = _required_text(issuer, "issuer").rstrip("/")
    if not issuer:
        raise ValueError("issuer must contain a non-empty value after removing trailing separators")
    subject = _required_text(subject, "subject")
    return f"afp:v1:{kind}:{_segment(provider)}:{_segment(issuer)}:{_segment(subject)}"


def parse_canonical_principal_id(value: str) -> PrincipalRef:
    """Parse and verify a canonical principal ID without repairing it."""
    value = _required_text(value, "user_id")
    parts = value.split(":")
    if len(parts) != 6 or parts[:2] != ["afp", "v1"] or parts[2] not in {"human", "service", "system"}:
        raise ValueError("user_id is not a canonical AgentFlow principal ID")
    ref = PrincipalRef(
        kind=cast(PrincipalKind, parts[2]),
        provider=_decode_segment(parts[3]),
        issuer=_decode_segment(parts[4]),
        subject=_decode_segment(parts[5]),
    )
    if ref.user_id != value:
        raise ValueError("user_id is not canonically encoded")
    return ref


class PrincipalRef(BaseModel):
    """Immutable provider-qualified identity established by authentication."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str
    issuer: str
    subject: str
    kind: PrincipalKind

    @field_validator("provider", "issuer", "subject")
    @classmethod
    def _validate_required_text(cls, value: str, info) -> str:
        value = _required_text(value, info.field_name)
        if info.field_name == "issuer":
            value = value.rstrip("/")
            if not value:
                raise ValueError("issuer must contain a non-empty value after removing trailing separators")
        return value

    @computed_field
    @property
    def user_id(self) -> str:
        return canonical_principal_id(
            provider=self.provider,
            issuer=self.issuer,
            subject=self.subject,
            kind=self.kind,
        )


def local_dev_principal_ref(*, subject: str = DEFAULT_LOCAL_DEV_SUBJECT) -> PrincipalRef:
    """Return the principal used by the local development auth bypass."""
    return PrincipalRef(
        provider=LOCAL_DEV_PROVIDER,
        issuer=LOCAL_DEV_ISSUER,
        subject=subject,
        kind="human",
    )


class DelegatedActor(BaseModel):
    """Signed on-behalf-of human identity carried by a service credential."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    identity: PrincipalRef
    claim: Literal["actor_user_id"] = "actor_user_id"

    @model_validator(mode="after")
    def _require_human_actor(self) -> DelegatedActor:
        if self.identity.kind != "human":
            raise ValueError("delegated actor identity must be human")
        return self


class AuthenticatedPrincipal(BaseModel):
    """One immutable principal used by ownership, tools, usage, and policy."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    identity: PrincipalRef
    credential_identity: PrincipalRef | None = None
    delegated_actor: DelegatedActor | None = None
    tenant_name: str
    email: str | None = None
    name: str | None = None
    auth0_client_id: str | None = None
    token_scopes: tuple[str, ...] = ()
    token_use: str | None = None
    account_id: str | None = None
    authorized_account_id: str | None = None
    parent_account_id: str | None = None
    root_account_id: str | None = None
    account_type: str | None = None
    role: str | None = None
    deployment_env: str | None = None
    runtime_provider: str | None = None
    runtime_scope_path: tuple[dict[str, Any], ...] = ()
    runtime_effective_config: dict[str, Any] = Field(default_factory=dict)
    runtime_budget_context: BudgetContext | None = None
    runtime_run_budget: RunBudget | None = None
    runtime_context: dict[str, Any] = Field(default_factory=dict)
    runtime_model_policy_overlay: dict[str, Any] | None = Field(default=None, exclude=True, repr=False)
    token_claims: dict[str, Any] = Field(default_factory=dict)
    raw_token: str | None = Field(default=None, repr=False)
    admin_tenant_name: str | None = None

    @model_validator(mode="after")
    def _validate_delegation(self) -> AuthenticatedPrincipal:
        if self.delegated_actor is None:
            if self.credential_identity is not None and self.credential_identity != self.identity:
                raise ValueError("credential_identity may differ from identity only for signed delegation")
            return self
        if self.credential_identity is None or self.credential_identity.kind != "service":
            raise ValueError("delegated principals require a service credential identity")
        if self.identity != self.delegated_actor.identity:
            raise ValueError("effective identity must match delegated_actor.identity")
        return self

    @computed_field
    @property
    def user_id(self) -> str:
        return self.identity.user_id

    @computed_field
    @property
    def principal_type(self) -> Literal["user", "machine", "system"]:
        if self.identity.kind == "service":
            return "machine"
        if self.identity.kind == "system":
            return "system"
        return "user"

    @computed_field
    @property
    def principal_kind(self) -> PrincipalKind:
        return self.identity.kind

    @computed_field
    @property
    def token_subject(self) -> str:
        return (self.credential_identity or self.identity).subject
