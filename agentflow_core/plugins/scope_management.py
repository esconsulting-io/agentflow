"""Explicit, optional directory callbacks. Storage and atomic comparisons belong to the directory."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from agentflow_core.plugins.contracts import AuthPrincipal, ScopeRef
from agentflow_core.utils.validation import is_exact_str


def _exact(value: str) -> str:
    if not is_exact_str(value) or "\x00" in value:
        raise ValueError("Expected nonblank text without padding or NUL")
    return value


_Text = Annotated[str, Field(max_length=255), AfterValidator(_exact)]
_Path = Annotated[tuple[ScopeRef, ...], Field(strict=False, min_length=1, max_length=100)]


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, revalidate_instances="always")


class ScopeCreate(_Contract):
    provider_id: _Text
    level: _Text
    parent_path: tuple[ScopeRef, ...] = Field(strict=False, max_length=99)
    name: _Text


class ScopeRename(_Contract):
    path: _Path
    name: _Text
    revision: int = Field(ge=0)


class ManagedScope(_Contract):
    tenant_name: _Text
    path: _Path
    name: _Text
    revision: int = Field(ge=0)


class ScopeGrantTarget(_Contract):
    path: _Path
    subject: _Text


class ScopeGrantQuery(ScopeGrantTarget):
    limit: int = Field(default=100, ge=1, le=100)


class ScopeGrantList(ScopeGrantTarget):
    """Direct assignment and extension-confirmed sources of inherited access at this exact path."""

    tenant_name: _Text
    direct: bool
    inherited_from: tuple[ScopeRef, ...] = Field(strict=False, max_length=100)
    truncated: bool


class ScopeGrantChange(ScopeGrantTarget):
    tenant_name: _Text
    direct: bool
    changed: bool


class ScopeManagementConflict(Exception):
    """The provider guarantees no write occurred (duplicate create or stale revision)."""


class ScopeManagementDenied(Exception):
    """The provider refused access before changing anything."""


ScopeOperation = Literal["create", "rename", "list_grants", "grant", "revoke"]


@dataclass(frozen=True, slots=True, kw_only=True)
class ScopeManagement:
    """Set scope_management on a directory instance. Each supplied callback opts into one operation."""

    create: Callable[[AuthPrincipal, ScopeCreate], Awaitable[ManagedScope]] | None = None
    rename: Callable[[AuthPrincipal, ScopeRename], Awaitable[ManagedScope]] | None = None
    list_grants: Callable[[AuthPrincipal, ScopeGrantQuery], Awaitable[ScopeGrantList]] | None = None
    grant: Callable[[AuthPrincipal, ScopeGrantTarget], Awaitable[ScopeGrantChange]] | None = None
    revoke: Callable[[AuthPrincipal, ScopeGrantTarget], Awaitable[ScopeGrantChange]] | None = None
