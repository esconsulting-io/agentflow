"""Canonical authenticated-principal contracts.

Principal IDs are derived only from verified authentication facts. The wire
format is deterministic and reversible::

    afp:v1:<kind>:<base64url(provider)>:<base64url(issuer)>:<base64url(subject)>

Base64url segments omit padding. Including kind and issuer prevents otherwise
valid equal subjects from colliding across trusted issuers or principal kinds.
"""

from __future__ import annotations

from base64 import urlsafe_b64decode, urlsafe_b64encode
from typing import Any, Literal, cast, get_args

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator, model_validator

from framework.budget.context import BudgetContext
from framework.budget.run_budget import RunBudget
from framework.utils.validation import is_exact_str

SLACK_BOT_PROVIDER = "slack-bot"
TEAMS_BOT_PROVIDER = "teams-bot"

PrincipalKind = Literal["human", "service", "system"]

TokenUse = Literal[
    # Scoped runtime-session JWT minted by AgentFlow (framework.execution.runtime_session_tokens).
    "runtime_session",
    # In-process credential for queued or delegated work acting for a captured principal.
    "internal_proxy",
    # Auth-service machine token.
    "client_credentials",
    # Auth-service token exchanged for a user.
    "user_exchange",
    # Legacy Auth0 machine token: its ``gty`` grant type, spelled the Auth0 way.
    "client-credentials",
]
"""Every ``token_use`` AgentFlow issues or accepts. Authorization reads it through the principal's predicates."""

_TOKEN_USES: frozenset[str] = frozenset(get_args(TokenUse))


def parse_token_use(value: object) -> TokenUse | None:
    """Return ``value`` as a known token use, or ``None`` for a missing or unrecognized one.

    An unrecognized value grants nothing: every authorization check compares against a known token use.
    """
    if isinstance(value, str) and value in _TOKEN_USES:
        return cast(TokenUse, value)
    return None


LOCAL_DEV_PROVIDER = "agentflow-dev"
LOCAL_DEV_ISSUER = "agentflow://local-development"
DEFAULT_LOCAL_DEV_SUBJECT = "dev|local-dev-user"


def _required_text(value: str, field_name: str) -> str:
    if not is_exact_str(value):
        raise ValueError(f"{field_name} must be a non-empty string without padding")
    return value


def _segment(value: str) -> str:
    return urlsafe_b64encode(value.encode("utf-8")).decode("ascii").rstrip("=")


def _decode_segment(value: str) -> str:
    try:
        return urlsafe_b64decode(value + "=" * (-len(value) % 4)).decode("utf-8")
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("invalid canonical principal ID segment") from exc


def normalize_issuer(issuer: str) -> str:
    """Return the issuer without trailing slashes; reject padded or empty issuers."""
    issuer = _required_text(issuer, "issuer").rstrip("/")
    if not issuer:
        raise ValueError("issuer must contain a non-empty value after removing trailing separators")
    return issuer


def canonical_principal_id(*, provider: str, issuer: str, subject: str, kind: PrincipalKind) -> str:
    """Derive the durable principal key from verified identity facts."""
    provider = _required_text(provider, "provider")
    issuer = normalize_issuer(issuer)
    subject = _required_text(subject, "subject")
    return f"afp:v1:{kind}:{_segment(provider)}:{_segment(issuer)}:{_segment(subject)}"


def parse_canonical_principal_id(value: str) -> PrincipalRef:
    """Parse and verify a canonical principal ID without repairing it."""
    value = _required_text(value, "user_id")
    parts = value.split(":")
    if len(parts) != 6 or parts[:2] != ["afp", "v1"] or parts[2] not in get_args(PrincipalKind):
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
        if info.field_name == "issuer":
            return normalize_issuer(value)
        return _required_text(value, info.field_name)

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
    token_use: TokenUse | None = None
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
    #: Present in stored evaluation-job principal snapshots; never set or read.
    admin_tenant_name: str | None = None

    def past_run_cap(self) -> AuthenticatedPrincipal:
        """This principal with its calls counted toward its run's spend but never refused by the run's cap."""
        if self.runtime_run_budget is None:
            return self
        counted = self.runtime_run_budget.model_copy(update={"enforced": False})
        return self.model_copy(update={"runtime_run_budget": counted})

    @field_validator("token_use", mode="before")
    @classmethod
    def _known_token_use(cls, value: object) -> TokenUse | None:
        """Stored principal snapshots (queued evaluation and Lab jobs) may predate ``TokenUse``: map, never fail."""
        return parse_token_use(value)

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

    @property
    def has_personal_account(self) -> bool:
        """Linked channel users run as their account. Workspace-only members retain a channel identity."""
        return self.identity.kind == "human" and self.identity.provider not in {"slack", "teams"}

    @property
    def is_runtime_session(self) -> bool:
        """Authenticated with a scoped runtime-session token: never an admin, and bound to its scope path."""
        return self.token_use == "runtime_session"

    @property
    def is_internal_proxy(self) -> bool:
        """An in-process credential that acts for a captured principal (queued and delegated work)."""
        return self.token_use == "internal_proxy"

    @property
    def is_machine(self) -> bool:
        """A service (machine) principal rather than a human or the system."""
        return self.identity.kind == "service"

    @computed_field
    @property
    def user_id(self) -> str:
        return self.identity.user_id

    @computed_field
    @property
    def principal_kind(self) -> PrincipalKind:
        return self.identity.kind


# Owns every evaluation candidate and judge conversation. It never executes or funds a turn: the run owner still
# funds dispatch and the eval-environment persona still acts for tools; humans read these conversations only
# through the viewer share each evaluation dispatch grants.
EVALUATION_SERVICE_IDENTITY = PrincipalRef(
    provider="agentflow",
    issuer="agentflow://evaluations",
    subject="evaluation-runner",
    kind="service",
)
