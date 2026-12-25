"""Core contracts for AgentFlow plugin extensions."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agentflow_core.utils.validation import is_exact_str

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

PrincipalType = Literal["user", "machine", "service", "admin"]
ResourceDecisionStrategy = Literal["enablement", "catalog", "configuration", "partitioned"]


class PluginProviderUnavailableError(RuntimeError):
    """Raised when a configured provider dependency is temporarily unavailable."""


def _exact_text(value: str, *, field_name: str) -> str:
    if not is_exact_str(value):
        raise ValueError(f"{field_name} must be non-empty without leading or trailing whitespace")
    return value


def _label_text(value: str, *, field_name: str) -> str:
    """Accept a human-readable label verbatim; only a blank one is invalid."""
    if not value.strip():
        raise ValueError(f"{field_name} cannot be blank")
    return value


class _StrictContractModel(BaseModel):
    """Shared exact-contract defaults for plugin data exchanged at boundaries."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class AuthPrincipal(_StrictContractModel):
    """Normalized authenticated identity returned by an auth plugin."""

    provider: str
    issuer: str
    subject: str
    principal_type: PrincipalType = "user"
    tenant_name: str | None = None
    tenant_id: str | None = None
    user_id: str | None = None
    email: str | None = None
    display_name: str | None = None
    scopes: tuple[str, ...] = ()
    claims: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)
    asserted_scope: ScopePath | None = None
    #: Metadata keys the provider considers safe to embed in a browser session.
    #: Provider vocabulary is provider-owned: core forwards exactly these keys and
    #: never interprets their names. A provider that declares none exposes none.
    public_metadata_keys: tuple[str, ...] = ()
    #: Metadata keys kept in the server-owned runtime session snapshot and
    #: handed back to the tenant mapper and scope resolver on refresh. Providers
    #: list every key those components read; an unlisted key is absent on
    #: refresh. These values must never include the upstream bearer token.
    runtime_metadata_keys: tuple[str, ...] = ()

    @field_validator("provider", "issuer", "subject")
    @classmethod
    def _required_text(cls, value: str, info) -> str:
        return _exact_text(value, field_name=info.field_name)

    @field_validator("tenant_name", "tenant_id", "user_id", "email")
    @classmethod
    def _optional_text(cls, value: str | None, info) -> str | None:
        if value is None:
            return None
        return _exact_text(value, field_name=info.field_name)

    @field_validator("display_name")
    @classmethod
    def _display_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _label_text(value, field_name="display_name")

    @field_validator("scopes")
    @classmethod
    def _scope_values(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for scope in value:
            _exact_text(scope, field_name="scopes")
        return value

    @field_validator("public_metadata_keys", "runtime_metadata_keys")
    @classmethod
    def _metadata_key_values(cls, value: tuple[str, ...], info) -> tuple[str, ...]:
        for key in value:
            _exact_text(key, field_name=info.field_name)
        return value


class ScopeRef(_StrictContractModel):
    """Stable external scope reference, such as an account, location, or org node."""

    provider: str
    scope_type: str
    scope_id: str

    @field_validator("provider", "scope_type", "scope_id")
    @classmethod
    def _required_text(cls, value: str, info) -> str:
        return _exact_text(value, field_name=info.field_name)


class ScopeWriteRequest(_StrictContractModel):
    """Formal scope references saved together in one caller-owned transaction."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    scope: ScopeRef
    related_scope_ids: tuple[str, ...] = ()

    @field_validator("related_scope_ids")
    @classmethod
    def _exact_related_ids(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not item or item != item.strip() for item in value):
            raise ValueError("related scope ids must be non-empty and unpadded")
        return value


@runtime_checkable
class TransactionalScopeWriteValidator(Protocol):
    """Optional resolver capability; locks and validation use the writing session.

    Acquire transaction locks before revalidation; never commit this session.
    Invalid references raise ValueError, unavailable validation raises
    PluginProviderUnavailableError. Neither failure may permit a write.
    """

    async def validate_scope_writes_in_session(
        self, *, session: AsyncSession, requests: tuple[ScopeWriteRequest, ...]
    ) -> None: ...


class ScopeOption(_StrictContractModel):
    """Selectable scope option exposed by a plugin-backed directory."""

    ref: ScopeRef
    display_name: str
    description: str | None = None
    parent_ref: ScopeRef | None = None
    disabled: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("display_name")
    @classmethod
    def _display_name(cls, value: str) -> str:
        return _label_text(value, field_name="display_name")

    @field_validator("description")
    @classmethod
    def _description(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _label_text(value, field_name="description")

    @model_validator(mode="after")
    def _parent_provider_matches(self) -> ScopeOption:
        if self.parent_ref is not None and self.parent_ref.provider != self.ref.provider:
            raise ValueError("parent_ref.provider must match ref.provider")
        return self


class ScopeDirectoryError(RuntimeError):
    """Raised when an external scope directory cannot serve a request."""


class ScopeDirectoryLoadingError(ScopeDirectoryError):
    """Signal that a slow external directory is hydrating in the background."""

    def __init__(
        self,
        message: str = "Scope directory options are still loading.",
        *,
        partial_options: Sequence[ScopeOption] = (),
        retry_after_seconds: float = 1.0,
    ) -> None:
        if not retry_after_seconds > 0:
            raise ValueError("retry_after_seconds must be positive")
        super().__init__(message)
        self.partial_options = tuple(partial_options)
        self.retry_after_seconds = retry_after_seconds


class ScopePath(_StrictContractModel):
    """Resolved path from a directory root to a concrete scope."""

    segments: tuple[ScopeOption, ...]

    @model_validator(mode="after")
    def _validate_segments(self) -> ScopePath:
        if not self.segments:
            raise ValueError("segments cannot be empty")
        provider = self.segments[0].ref.provider
        for segment in self.segments:
            if segment.ref.provider != provider:
                raise ValueError("all scope path segments must use the same provider")
        return self

    @property
    def leaf(self) -> ScopeRef:
        return self.segments[-1].ref


class TenantMapping(_StrictContractModel):
    """Mapping from an external plugin scope to an AgentFlow tenant."""

    provider: str
    scope: ScopeRef
    tenant_name: str
    tenant_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("provider", "tenant_name")
    @classmethod
    def _required_text(cls, value: str, info) -> str:
        return _exact_text(value, field_name=info.field_name)

    @field_validator("tenant_id")
    @classmethod
    def _optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _exact_text(value, field_name="tenant_id")

    @model_validator(mode="after")
    def _scope_provider_matches(self) -> TenantMapping:
        if self.scope.provider != self.provider:
            raise ValueError("scope.provider must match provider")
        return self


@runtime_checkable
class AuthProvider(Protocol):
    """Authenticate a bearer token into a normalized AgentFlow principal.

    The same contract serves admin requests and runtime session launches; the
    provider kind it is registered under decides which one it answers.
    """

    async def authenticate(
        self,
        *,
        token: str | None,
        headers: Mapping[str, str] | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> AuthPrincipal | None: ...


AdminAuthProvider = AuthProvider
RuntimeAuthProvider = AuthProvider


class MachineTokenMatcher(Protocol):
    """Optional capability of a machine auth provider: say which bearer tokens are its own.

    AgentFlow sends each token to exactly one verifier and asks this before anything is verified. Define it whenever
    users and machines share an issuer: without it, a token from a trusted user issuer goes to the user verifier.
    """

    def supports(self, *, token: str, unverified_claims: Mapping[str, Any] | None) -> bool:
        """Return whether this provider must verify ``token``.

        The claims are unverified, read-only, and ``None`` for a token that is not a JWT. The method is synchronous
        and runs on every request, so it must not do I/O. Raising, or returning anything but a bool, fails the
        request with 503.
        """
        ...


class TenantAccess(_StrictContractModel):
    """One verified sign-in's tenant-bound identity and navigation role."""

    principal: AuthPrincipal
    role: Literal["admin", "member"]


@runtime_checkable
class TenantDirectoryProvider(Protocol):
    """Optional capability of the selected admin auth provider.

    Verify the bearer without tenant hints. Return None for invalid credentials,
    an empty tuple for no memberships, or one principal per authorized tenant.
    Raise on outages. Never derive membership from the ambient tenant.
    """

    async def list_tenant_access(self, *, token: str) -> tuple[TenantAccess, ...] | None: ...


@runtime_checkable
class ScopeDirectoryProvider(Protocol):
    """List selectable external scopes available to a principal.

    Providers may declare a list or tuple of ScopeLevel as scope_levels.
    Explicit can_enter on every typed level with at least one True opts into
    member discovery. Filter by principal and active tenant, including when
    the parent is forged. Return only visible direct children in stable order.
    Scope references are tenant-local. Exchange independently authorizes entry.
    """

    async def list_scope_options(
        self,
        *,
        principal: AuthPrincipal,
        parent: ScopeRef | None = None,
    ) -> Sequence[ScopeOption]: ...


@runtime_checkable
class ScopeResolver(Protocol):
    """Resolve a scope reference into a validated path."""

    async def resolve_scope_path(
        self,
        *,
        principal: AuthPrincipal,
        scope: ScopeRef,
    ) -> ScopePath | None: ...


class PersonalScopePolicy(ABC):
    """Optional resolver policy for personal resources. Both checks are local."""

    @abstractmethod
    def require_personal_scope_partition(self, *, scope: ScopeRef) -> None:
        """Raise PermissionError if the verified scope cannot hold personal resources."""
        ...

    @abstractmethod
    def authorize_personal_scope(self, *, principal: AuthPrincipal, scope: ScopeRef, is_tenant_admin: bool) -> None:
        """Raise PermissionError if this caller cannot select the scope for personal resources."""
        ...


class ConversationScopePolicy(ABC):
    """Optional resolver policy for tenant-admin conversation reads."""

    @abstractmethod
    def conversation_read_scope(self, *, path: ScopePath) -> Literal["tenant", "exact"] | frozenset[str]:
        """Return tenant root visibility, exact visibility, or visible immediate child types.

        A nonempty set includes the selected partition and those child types.
        Raise PermissionError to reject a scope. Core validates the path and
        partitions the results within the authenticated tenant.
        """
        ...


@runtime_checkable
class ValidatedScopePathResolver(Protocol):
    """Re-resolve a complete path against its authoritative hierarchy."""

    async def resolve_validated_scope_path(
        self,
        *,
        principal: AuthPrincipal,
        path: tuple[ScopeRef, ...],
    ) -> ScopePath: ...


@runtime_checkable
class TenantMappingProvider(Protocol):
    """Resolve the AgentFlow tenant associated with an external scope."""

    async def resolve_tenant_mapping(
        self,
        *,
        principal: AuthPrincipal,
        scope: ScopeRef | None = None,
    ) -> TenantMapping | None: ...


__all__ = [
    "AdminAuthProvider",
    "AuthPrincipal",
    "AuthProvider",
    "MachineTokenMatcher",
    "PluginProviderUnavailableError",
    "ConversationScopePolicy",
    "PersonalScopePolicy",
    "PrincipalType",
    "ResourceDecisionStrategy",
    "RuntimeAuthProvider",
    "ScopeDirectoryError",
    "ScopeDirectoryLoadingError",
    "ScopeDirectoryProvider",
    "ScopeOption",
    "ScopePath",
    "ScopeRef",
    "ScopeWriteRequest",
    "TransactionalScopeWriteValidator",
    "ScopeResolver",
    "ValidatedScopePathResolver",
    "TenantAccess",
    "TenantDirectoryProvider",
    "TenantMapping",
    "TenantMappingProvider",
]
