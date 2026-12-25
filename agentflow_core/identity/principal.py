"""Canonical authenticated-principal contracts.

Principal IDs are derived only from verified authentication facts. The wire
format is deterministic and reversible::

    afp:v1:<kind>:<base64url(provider)>:<base64url(issuer)>:<base64url(subject)>

Base64url segments omit padding. Including kind and issuer prevents otherwise
valid equal subjects from colliding across trusted issuers or principal kinds.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any, Literal, cast, get_args

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator, model_validator

from agentflow_core.plugins.budget_context import BudgetContext, RunBudget
from agentflow_core.utils.principal_ref import PrincipalKind, PrincipalRef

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


current_auth_principal: ContextVar[AuthenticatedPrincipal | None] = ContextVar("current_auth_principal", default=None)
current_is_tenant_admin: ContextVar[bool] = ContextVar("current_is_tenant_admin", default=False)


# Owns every evaluation candidate and judge conversation. It never executes or funds a turn: the run owner still
# funds dispatch and the eval-environment persona still acts for tools; humans read these conversations only
# through the viewer share each evaluation dispatch grants.
EVALUATION_SERVICE_IDENTITY = PrincipalRef(
    provider="agentflow",
    issuer="agentflow://evaluations",
    subject="evaluation-runner",
    kind="service",
)
