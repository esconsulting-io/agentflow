"""Generic tenant-admin APIs for plugin-backed external scopes."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, model_validator

from agentflow_core.app.api_errors import ApiError, legacy_detail_message
from agentflow_core.app.authorization import TENANT_ADMIN, authorize
from agentflow_core.app.endpoints.budget import budget_mutation_metadata
from agentflow_core.app.endpoints.principal_guards import require_tenant_admin_principal
from agentflow_core.app.endpoints.scope_tenant_authorization import require_scope_tenant_mapping
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.budget.funder_authority import AuthorityUnavailable
from agentflow_core.catalog_ownership import CatalogOwnershipError
from agentflow_core.config.settings import settings as config_settings
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.runtime_partition import verified_scope_path
from agentflow_core.extension_settings import TENANT, sections
from agentflow_core.identity.plugin_adapter import to_plugin_auth_principal
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.knowledge.kb_lookup import load_knowledge_base_without_initialization
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.contracts import (
    AuthPrincipal,
    PluginProviderUnavailableError,
    ScopeOption,
    ScopePath,
    ScopeRef,
    TenantMapping as PluginTenantMapping,
    ValidatedScopePathResolver,
)
from agentflow_core.plugins.knowledge_scope import KnowledgeBaseScopeAuthority
from agentflow_core.plugins.registry import (
    DEFAULT_PROVIDER_ID,
    PluginProviderNotFoundError,
    is_builtin_provider,
    plugin_registry,
)
from agentflow_core.plugins.scope_levels import (
    ScopeLevelResponse,
    provider_levels,
    provider_metadata,
    string_value,
    titleize,
)
from agentflow_core.scoping._scoped_storage_common import validate_key, validate_required_string
from agentflow_core.scoping.extension_settings import InvalidSettings, describe_settings, save_settings
from agentflow_core.scoping.resource_binding_writes import ScopedResourceBinding
from agentflow_core.scoping.scoped_config_effective_service import (
    EffectiveConfigSource,
    EffectiveResourceDecision,
    EffectiveScopedConfig,
    ScopedConfigEffectiveService,
)
from agentflow_core.scoping.scoped_config_override_service import (
    ScopedConfigConflictError,
    ScopedConfigOverride,
    ScopedConfigOverrideService,
)
from agentflow_core.scoping.scoped_resource_binding_service import ScopedResourceBindingService
from agentflow_core.scoping.tenant_mapping_service import TenantMapping, TenantMappingService

logger = get_logger()
router = APIRouter(prefix="/admin/scopes", tags=["admin-scopes"])
# Read-only scope directory for Bridge runtime sessions. Same provider-neutral
# lookup as the admin router; the session may only enumerate inside the scope
# path it was issued against.
runtime_router = APIRouter(prefix="/scopes", tags=["scopes"])

_ADMIN_DETAIL = "Tenant admin permission required for scope administration."


class ScopeProviderResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    provider_id: str
    label: str
    display_name: str
    description: str | None = None
    levels: list[ScopeLevelResponse]
    metadata: dict[str, Any] = Field(default_factory=dict)


class ScopeProviderListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    providers: list[ScopeProviderResponse]


class ScopeRefResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str
    scope_type: str
    scope_id: str


class ScopeOptionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    label: str
    value: str
    level_id: str
    display_name: str
    description: str | None = None
    parent_level_id: str | None = None
    parent_value: str | None = None
    disabled: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)
    ref: ScopeRefResponse
    parent_ref: ScopeRefResponse | None = None


class ScopeOptionListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[ScopeOptionResponse]
    options: list[ScopeOptionResponse]


class ScopePathResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_id: str
    scope: ScopeRefResponse
    path: list[ScopeRefResponse]
    segments: list[ScopeOptionResponse]
    resolved: bool


ScopeKey = Annotated[str, AfterValidator(lambda value: validate_key(value, "scope key"))]
ScopeText = Annotated[str, AfterValidator(lambda value: validate_required_string(value, "scope value"))]


class ScopeRefRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: ScopeKey | None = None
    provider_id: ScopeKey | None = None
    scope_type: ScopeKey
    scope_id: ScopeText

    @model_validator(mode="after")
    def _validate_provider_aliases(self) -> ScopeRefRequest:
        if self.provider is not None and self.provider_id is not None and self.provider != self.provider_id:
            raise ValueError("provider and provider_id must match when both are provided")
        return self


class EffectiveConfigRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_id: ScopeKey
    scope: ScopeRefRequest | None = None
    path: list[ScopeRefRequest] = Field(default_factory=list)
    tenant_baseline: dict[str, Any] = Field(default_factory=dict)


class EffectiveConfigSourceResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_type: str
    provider: str | None = None
    scope_type: str | None = None
    scope_id: str | None = None
    display_name: str | None = None
    document: dict[str, Any]
    override_id: str | None = None


class ScopedResourceBindingResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str | None = None
    provider: str
    scope_type: str
    scope_id: str
    resource_type: str
    resource_id: str
    binding_action: str
    binding_document: dict[str, Any]
    inheritance_policy: str
    included_external_scope_ids: list[str]
    excluded_external_scope_ids: list[str]
    created_at: datetime | None = None
    updated_at: datetime | None = None


class ScopedResourceBindingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_id: ScopeKey
    scope_type: ScopeKey
    scope_id: ScopeText
    path: list[ScopeRefRequest] = Field(default_factory=list)
    resource_type: ScopeKey
    resource_id: ScopeText
    binding_action: ScopeKey | None = None
    binding_document: dict[str, Any] = Field(default_factory=dict)
    inheritance_policy: ScopeKey | None = None
    binding: ScopeKey | None = None
    action: ScopeKey | None = None
    included_external_scope_ids: list[ScopeText] = Field(default_factory=list)
    excluded_external_scope_ids: list[ScopeText] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_action_aliases(self) -> ScopedResourceBindingRequest:
        actions = {action for action in (self.binding_action, self.binding, self.action) if action is not None}
        if len(actions) > 1:
            raise ValueError("binding_action, binding, and action must match when provided together")
        return self

    def resolved_binding_action(self) -> str:
        return self.binding_action or self.action or self.binding or "add"

    def resolved_inheritance_policy(self) -> str:
        return self.inheritance_policy or "inherit"


class ScopedResourceBindingListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[ScopedResourceBindingResponse]
    bindings: list[ScopedResourceBindingResponse]


class EffectiveResourceDecisionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: str
    resource_type: str
    resource_id: str
    strategy: str | None
    binding_action: str
    enabled: bool | None
    binding_document: dict[str, Any]
    source_type: str
    provider: str
    scope_type: str
    scope_id: str
    binding_id: str | None
    registered: bool


class EffectiveToolDecisionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resource_type: str
    resource_id: str
    binding_action: str
    enabled: bool | None
    binding_document: dict[str, Any]
    source_type: str
    provider: str
    scope_type: str
    scope_id: str
    binding_id: str | None


class EffectiveConfigResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_id: str
    path: list[ScopeRefResponse]
    config: dict[str, Any]
    sources: list[EffectiveConfigSourceResponse]
    resource_bindings: list[ScopedResourceBindingResponse]
    resource_decisions: list[EffectiveResourceDecisionResponse]
    tool_decisions: list[EffectiveToolDecisionResponse]


class ScopedConfigOverrideRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_id: ScopeKey
    scope_type: ScopeKey
    scope_id: ScopeText
    path: list[ScopeRefRequest] = Field(default_factory=list)
    expected_lock_version: int = Field(default=0, strict=True, ge=0)
    override_document: dict[str, Any]
    display_name: ScopeText | None = None
    reason: str = Field(
        default="Administrative scoped configuration update", strict=True, min_length=1, max_length=1000, pattern=r"\S"
    )


class ScopedConfigOverrideResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str | None = None
    provider: str
    scope_type: str
    scope_id: str
    display_name: str | None = None
    override_document: dict[str, Any]
    created_by_user_id: str | None = None
    updated_by_user_id: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    lock_version: int = 1


class ScopedBudgetPatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_id: ScopeKey
    scope_type: ScopeKey
    scope_id: ScopeText
    path: list[ScopeRefRequest] = Field(default_factory=list)
    expected_lock_version: int = Field(ge=0)
    fields: dict[str, Any]
    display_name: ScopeText | None = None
    reason: str = Field(
        default="Administrative scoped budget update", strict=True, min_length=1, max_length=1000, pattern=r"\S"
    )


class ScopedConfigOverrideGetResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_id: str
    scope_type: str
    scope_id: str
    override: ScopedConfigOverrideResponse | None


class TenantMappingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_id: ScopeKey
    external_scope_type: ScopeKey
    external_scope_id: ScopeText
    agentflow_tenant: ScopeKey
    display_name: ScopeText | None = None


class TenantMappingResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_id: ScopeKey
    scope_type: ScopeKey | None = None
    scope_id: ScopeText | None = None
    persist: bool = False

    @model_validator(mode="after")
    def _validate_scope_pair(self) -> TenantMappingResolveRequest:
        if (self.scope_type is None) != (self.scope_id is None):
            raise ValueError("scope_type and scope_id must be provided together")
        return self


class TenantMappingResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str | None = None
    provider: str
    external_scope_type: str
    external_scope_id: str
    display_name: str | None = None
    agentflow_tenant: str
    created_at: datetime | None = None
    updated_at: datetime | None = None
    source: str = "storage"
    persisted: bool = True


class TenantMappingListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[TenantMappingResponse]
    mappings: list[TenantMappingResponse]


class DeleteResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    deleted: bool


def get_tenant_mapping_service() -> TenantMappingService:
    return TenantMappingService()


def get_scoped_config_override_service() -> ScopedConfigOverrideService:
    return ScopedConfigOverrideService()


def get_scoped_resource_binding_service() -> ScopedResourceBindingService:
    return ScopedResourceBindingService()


def get_scoped_config_effective_service(
    override_service: ScopedConfigOverrideService = Depends(get_scoped_config_override_service),
    resource_binding_service: ScopedResourceBindingService = Depends(get_scoped_resource_binding_service),
) -> ScopedConfigEffectiveService:
    return ScopedConfigEffectiveService(
        override_service=override_service,
        resource_binding_service=resource_binding_service,
    )


async def _require_scope_admin(
    current_principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AuthenticatedPrincipal:
    await require_tenant_admin_principal(current_principal, detail=_ADMIN_DETAIL)
    return current_principal


# Mutating scope-administration routes (SEC-2).
ScopeAdmin = authorize(TENANT_ADMIN, detail=_ADMIN_DETAIL, principal=Depends(get_current_principal))


async def _require_scope_directory_reader(
    current_principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AuthenticatedPrincipal:
    """Allow a tenant admin, or a runtime session reading its own hierarchy."""
    if current_principal.is_runtime_session:
        return current_principal
    await require_tenant_admin_principal(current_principal, detail=_ADMIN_DETAIL)
    return current_principal


def _require_parent_within_session(
    principal: AuthenticatedPrincipal,
    *,
    provider_id: str,
    parent: ScopeRef | None,
) -> None:
    """Confine a runtime session to the scope path its token was issued against.

    Core stays provider-neutral here: it compares canonical refs and never
    interprets what a level means.
    """
    if not principal.is_runtime_session:
        return
    if parent is None:
        raise ApiError(
            400,
            ErrorCode.SCOPE_SESSION_PARENT_REQUIRED,
            "A runtime session must name the parent scope it is enumerating.",
        )
    session_refs = {
        (
            str(segment.get("provider") or ""),
            str(segment.get("scopeType") or ""),
            str(segment.get("scopeId") or ""),
        )
        for segment in principal.runtime_scope_path
    }
    if (parent.provider, parent.scope_type, parent.scope_id) not in session_refs:
        raise ApiError(
            403,
            ErrorCode.SCOPE_SESSION_HIERARCHY_FORBIDDEN,
            "Scope options are limited to the session's own hierarchy.",
        )


def _session_scope_metadata(principal: AuthenticatedPrincipal) -> dict[str, str]:
    """Expose the session's own scope levels as provider-neutral metadata."""
    metadata: dict[str, str] = {}
    for segment in principal.runtime_scope_path:
        scope_type = str(segment.get("scopeType") or "").strip()
        scope_id = str(segment.get("scopeId") or "").strip()
        if scope_type and scope_id:
            metadata[f"{scope_type}_id"] = scope_id
    return metadata


def _plugin_principal(
    current_principal: AuthenticatedPrincipal,
    *,
    extra_metadata: Mapping[str, Any] | None = None,
) -> AuthPrincipal:
    return to_plugin_auth_principal(
        current_principal,
        extra_metadata=extra_metadata,
    )


def _configured_provider_id(kind: str) -> str:
    if kind == "scope_directory":
        return config_settings.AGENTFLOW_SCOPE_DIRECTORY_PROVIDER.strip() or DEFAULT_PROVIDER_ID
    if kind == "scope_resolver":
        return config_settings.AGENTFLOW_SCOPE_RESOLVER_PROVIDER.strip() or DEFAULT_PROVIDER_ID
    if kind == "tenant_mapping":
        return config_settings.AGENTFLOW_TENANT_MAPPING_PROVIDER.strip() or DEFAULT_PROVIDER_ID
    raise ValueError(f"Unsupported provider kind: {kind}")


def _configured_scope_provider_ids() -> set[str]:
    return {
        provider_id
        for provider_id in (
            _configured_provider_id("scope_directory"),
            _configured_provider_id("scope_resolver"),
            _configured_provider_id("tenant_mapping"),
        )
        if not is_builtin_provider(provider_id)
    }


def _ensure_selected_provider(provider_id: str, *, kind: str) -> str:
    configured_provider_id = _configured_provider_id(kind)
    if not provider_id.strip():
        raise ApiError(400, ErrorCode.SCOPE_PROVIDER_ID_INVALID, "provider_id must be non-empty")
    if is_builtin_provider(configured_provider_id):
        raise ApiError(404, ErrorCode.SCOPE_PROVIDER_NOT_FOUND, f"No {kind} provider is configured.")
    if provider_id != configured_provider_id:
        raise ApiError(
            404, ErrorCode.SCOPE_PROVIDER_NOT_FOUND, f"Provider {provider_id!r} is not the configured {kind} provider."
        )
    return provider_id


def _ensure_known_scope_provider(provider_id: str) -> str:
    if not provider_id.strip():
        raise ApiError(400, ErrorCode.SCOPE_PROVIDER_ID_INVALID, "provider_id must be non-empty")
    configured_ids = _configured_scope_provider_ids()
    if configured_ids and provider_id not in configured_ids:
        raise ApiError(
            404,
            ErrorCode.SCOPE_PROVIDER_NOT_FOUND,
            f"Provider {provider_id!r} is not configured for scope administration.",
        )
    return provider_id


def _provider_not_found(exc: PluginProviderNotFoundError) -> HTTPException:
    return ApiError(503, ErrorCode.SCOPE_PROVIDER_UNAVAILABLE, str(exc))


def _get_directory_provider(provider_id: str):
    selected_id = _ensure_selected_provider(provider_id, kind="scope_directory")
    try:
        return plugin_registry.get_scope_directory_provider(selected_id)
    except PluginProviderNotFoundError as exc:
        raise _provider_not_found(exc) from exc


def _get_resolver_provider(provider_id: str):
    selected_id = _ensure_selected_provider(provider_id, kind="scope_resolver")
    try:
        return plugin_registry.get_scope_resolver(selected_id)
    except PluginProviderNotFoundError as exc:
        raise _provider_not_found(exc) from exc


def _get_tenant_mapping_provider(provider_id: str):
    selected_id = _ensure_selected_provider(provider_id, kind="tenant_mapping")
    try:
        return plugin_registry.get_tenant_mapping_provider(selected_id)
    except PluginProviderNotFoundError as exc:
        raise _provider_not_found(exc) from exc


def _scope_ref_response(ref: ScopeRef) -> ScopeRefResponse:
    return ScopeRefResponse(provider=ref.provider, scope_type=ref.scope_type, scope_id=ref.scope_id)


def _scope_ref_from_parts(*, provider_id: str, scope_type: str, scope_id: str) -> ScopeRef:
    """Build a scope reference from request input, answering 400 for blank or padded values."""
    try:
        return ScopeRef(provider=provider_id, scope_type=scope_type, scope_id=scope_id)
    except ValidationError as exc:
        raise ApiError(
            400,
            ErrorCode.SCOPE_REFERENCE_INVALID,
            "Scope reference values must be non-empty without leading or trailing whitespace.",
        ) from exc


def _scope_refs_from_requests(provider_id: str, refs: list[ScopeRefRequest]) -> list[ScopeRef]:
    """Convert an asserted body path into canonical scope refs."""
    return [_scope_ref_from_request(ref, default_provider_id=provider_id) for ref in refs]


def _scope_refs_from_query(provider_id: str, refs: list[str]) -> list[ScopeRef]:
    """Convert an asserted query path of "scope_type:scope_id" pairs."""
    parsed: list[ScopeRef] = []
    for raw in refs:
        scope_type, _, scope_id = raw.partition(":")
        if not scope_type or not scope_id:
            raise ApiError(
                400, ErrorCode.SCOPE_PATH_INVALID, "Scoped mutation path segments must be 'scope_type:scope_id'."
            )
        parsed.append(_scope_ref_from_parts(provider_id=provider_id, scope_type=scope_type, scope_id=scope_id))
    return parsed


def _scope_ref_from_request(ref: ScopeRefRequest, *, default_provider_id: str) -> ScopeRef:
    provider_id = ref.provider_id or ref.provider or default_provider_id
    return _scope_ref_from_parts(provider_id=provider_id, scope_type=ref.scope_type, scope_id=ref.scope_id)


def _provider_response(provider_id: str, provider: object) -> ScopeProviderResponse:
    metadata = provider_metadata(provider)
    label = (
        string_value(provider, ("label", "display_label", "display_name", "name"))
        or string_value(metadata, ("label", "display_label", "display_name", "name"))
        or titleize(provider_id)
    )
    description = string_value(provider, ("description", "summary")) or string_value(
        metadata, ("description", "summary")
    )
    return ScopeProviderResponse(
        id=provider_id,
        provider_id=provider_id,
        label=label,
        display_name=label,
        description=description,
        levels=provider_levels(provider),
        metadata=metadata,
    )


def _scope_option_response(option: ScopeOption) -> ScopeOptionResponse:
    metadata = dict(option.metadata or {})
    ref = option.ref
    parent_ref = option.parent_ref
    option_id = metadata.get("option_id") or metadata.get("id")
    if not isinstance(option_id, str) or not option_id.strip():
        option_id = f"{ref.scope_type}:{ref.scope_id}"

    return ScopeOptionResponse(
        id=option_id,
        label=option.display_name,
        value=ref.scope_id,
        level_id=ref.scope_type,
        display_name=option.display_name,
        description=option.description,
        parent_level_id=parent_ref.scope_type if parent_ref is not None else None,
        parent_value=parent_ref.scope_id if parent_ref is not None else None,
        disabled=option.disabled,
        metadata=metadata,
        ref=_scope_ref_response(ref),
        parent_ref=_scope_ref_response(parent_ref) if parent_ref is not None else None,
    )


def _option_matches_query(option: ScopeOption, query_text: str | None) -> bool:
    if not query_text:
        return True
    needle = query_text.casefold()
    searchable = [
        option.display_name,
        option.description or "",
        option.ref.scope_type,
        option.ref.scope_id,
    ]
    return any(needle in value.casefold() for value in searchable)


def _path_response(
    *,
    provider_id: str,
    scope: ScopeRef,
    path: tuple[ScopeRef, ...],
    segments: list[ScopeOptionResponse],
    resolved: bool,
) -> ScopePathResponse:
    return ScopePathResponse(
        provider_id=provider_id,
        scope=_scope_ref_response(scope),
        path=[_scope_ref_response(path_scope) for path_scope in path],
        segments=segments,
        resolved=resolved,
    )


def _path_refs_from_scope_path(scope_path: ScopePath) -> tuple[ScopeRef, ...]:
    return tuple(segment.ref for segment in scope_path.segments)


async def _resolve_scope_path(
    *,
    provider_id: str,
    scope: ScopeRef,
    principal: AuthPrincipal,
) -> tuple[tuple[ScopeRef, ...], list[ScopeOptionResponse], bool]:
    resolver = _get_resolver_provider(provider_id)
    try:
        scope_path = await resolver.resolve_scope_path(principal=principal, scope=scope)
        if scope_path is not None and isinstance(resolver, ValidatedScopePathResolver):
            scope_path = await resolver.resolve_validated_scope_path(
                principal=principal,
                path=_path_refs_from_scope_path(scope_path),
            )
    except PluginProviderUnavailableError as exc:
        raise ApiError(
            503, ErrorCode.SCOPE_HIERARCHY_UNAVAILABLE, "Scope hierarchy is temporarily unavailable."
        ) from exc
    except ValueError as exc:
        raise ApiError(400, ErrorCode.SCOPE_PATH_INVALID, "Scope path is invalid.") from exc
    if scope_path is None:
        return (scope,), [], False
    return (
        _path_refs_from_scope_path(scope_path),
        [_scope_option_response(segment) for segment in scope_path.segments],
        True,
    )


async def _resolve_effective_path(
    *,
    provider_id: str,
    principal: AuthPrincipal,
    scope: ScopeRef | None,
    path: list[ScopeRef],
) -> tuple[ScopeRef, ...]:
    if path:
        if any(path_scope.provider != provider_id for path_scope in path):
            raise ApiError(
                400, ErrorCode.SCOPE_PATH_INVALID, f"Effective-config path scopes must use provider '{provider_id}'."
            )
        if scope is not None and path[-1] != scope:
            raise ApiError(
                400, ErrorCode.SCOPE_PATH_INVALID, "Effective-config path leaf must match the requested scope."
            )
        resolver = _get_resolver_provider(provider_id)
        if isinstance(resolver, ValidatedScopePathResolver):
            # The caller asserted a complete path. Validate it against the
            # provider's authoritative directory rather than requiring the
            # principal to already carry the ancestry: an admin browsing the
            # hierarchy has no Bridge-asserted scope to derive it from.
            try:
                validated = await resolver.resolve_validated_scope_path(
                    principal=principal,
                    path=tuple(path),
                )
            except PluginProviderUnavailableError as exc:
                raise ApiError(
                    503, ErrorCode.SCOPE_HIERARCHY_UNAVAILABLE, "Scope hierarchy is temporarily unavailable."
                ) from exc
            except ValueError as exc:
                raise ApiError(
                    400,
                    ErrorCode.SCOPE_PATH_INVALID,
                    "Effective-config path must exactly match the resolved scope path.",
                ) from exc
            if _path_refs_from_scope_path(validated) != tuple(path):
                raise ApiError(
                    400,
                    ErrorCode.SCOPE_PATH_INVALID,
                    "Effective-config path must exactly match the resolved scope path.",
                )
            return tuple(path)
        resolved_path, _segments, resolved = await _resolve_scope_path(
            provider_id=provider_id,
            scope=scope or path[-1],
            principal=principal,
        )
        if not resolved or resolved_path != tuple(path):
            raise ApiError(
                400, ErrorCode.SCOPE_PATH_INVALID, "Effective-config path must exactly match the resolved scope path."
            )
        return tuple(path)
    if scope is None:
        return ()
    try:
        resolved_path, _segments, _resolved = await _resolve_scope_path(
            provider_id=provider_id,
            scope=scope,
            principal=principal,
        )
        return resolved_path
    except HTTPException as exc:
        if exc.status_code != status.HTTP_404_NOT_FOUND:
            raise
        return (scope,)


async def _require_resolved_scope_leaf(
    *,
    provider_id: str,
    scope_type: str,
    scope_id: str,
    principal: AuthPrincipal,
    asserted_path: list[ScopeRef] | None = None,
) -> tuple[ScopeRef, ...]:
    """Resolve and verify a mutation target before writing scoped state."""
    scope = _scope_ref_from_parts(provider_id=provider_id, scope_type=scope_type, scope_id=scope_id)
    if asserted_path:
        # An admin mutating a scope it is browsing carries no Bridge-asserted
        # ancestry, so validate the asserted path against the provider's own
        # directory instead of requiring the principal to already know it.
        if asserted_path[-1] != scope:
            raise ApiError(
                400, ErrorCode.SCOPE_PATH_INVALID, "Scoped mutation target must resolve to an exact canonical path."
            )
        path = await _resolve_effective_path(
            provider_id=provider_id,
            principal=principal,
            scope=scope,
            path=list(asserted_path),
        )
        await require_scope_tenant_mapping(principal=principal, path=path)
        return path
    path, _segments, resolved = await _resolve_scope_path(
        provider_id=provider_id,
        scope=scope,
        principal=principal,
    )
    if not resolved or not path or path[-1] != scope:
        raise ApiError(
            400, ErrorCode.SCOPE_PATH_INVALID, "Scoped mutation target must resolve to an exact canonical path."
        )
    await require_scope_tenant_mapping(principal=principal, path=path)
    return path


def _source_response(source: EffectiveConfigSource) -> EffectiveConfigSourceResponse:
    return EffectiveConfigSourceResponse(
        source_type=source.source_type,
        provider=source.provider,
        scope_type=source.scope_type,
        scope_id=source.scope_id,
        display_name=source.display_name,
        document=source.document,
        override_id=source.override_id,
    )


def _binding_response(binding: ScopedResourceBinding) -> ScopedResourceBindingResponse:
    return ScopedResourceBindingResponse(
        id=binding.id,
        provider=binding.provider,
        scope_type=binding.scope_type,
        scope_id=binding.scope_id,
        resource_type=binding.resource_type,
        resource_id=binding.resource_id,
        binding_action=getattr(binding, "binding_action", "add") or "add",
        binding_document=dict(getattr(binding, "binding_document", {}) or {}),
        inheritance_policy=binding.inheritance_policy,
        included_external_scope_ids=binding.included_external_scope_ids,
        excluded_external_scope_ids=binding.excluded_external_scope_ids,
        created_at=binding.created_at,
        updated_at=binding.updated_at,
    )


def _effective_config_response(result: EffectiveScopedConfig) -> EffectiveConfigResponse:
    return EffectiveConfigResponse(
        provider_id=result.provider,
        path=[_scope_ref_response(scope) for scope in result.path],
        config=result.config,
        sources=[_source_response(source) for source in result.sources],
        resource_bindings=[_binding_response(binding) for binding in result.resource_bindings],
        resource_decisions=[_resource_decision_response(decision) for decision in result.resource_decisions],
        tool_decisions=[
            _tool_decision_response(decision)
            for decision in result.resource_decisions
            if decision.resource_type == "tool"
        ],
    )


def _resource_decision_response(decision: EffectiveResourceDecision) -> EffectiveResourceDecisionResponse:
    return EffectiveResourceDecisionResponse(
        version=decision.version,
        resource_type=decision.resource_type,
        resource_id=decision.resource_id,
        strategy=decision.strategy,
        binding_action=decision.binding_action,
        enabled=decision.enabled,
        binding_document=decision.binding_document,
        source_type=decision.source_type,
        provider=decision.provider,
        scope_type=decision.scope_type,
        scope_id=decision.scope_id,
        binding_id=decision.binding_id,
        registered=decision.registered,
    )


def _tool_decision_response(decision: EffectiveResourceDecision) -> EffectiveToolDecisionResponse:
    return EffectiveToolDecisionResponse(
        resource_type=decision.resource_type,
        resource_id=decision.resource_id,
        binding_action=decision.binding_action,
        enabled=decision.enabled,
        binding_document=decision.binding_document,
        source_type=decision.source_type,
        provider=decision.provider,
        scope_type=decision.scope_type,
        scope_id=decision.scope_id,
        binding_id=decision.binding_id,
    )


def _override_response(override: ScopedConfigOverride) -> ScopedConfigOverrideResponse:
    return ScopedConfigOverrideResponse(
        id=override.id,
        provider=override.provider,
        scope_type=override.scope_type,
        scope_id=override.scope_id,
        display_name=override.display_name,
        override_document=override.override_document,
        created_by_user_id=override.created_by_user_id,
        updated_by_user_id=override.updated_by_user_id,
        created_at=override.created_at,
        updated_at=override.updated_at,
        lock_version=override.lock_version,
    )


def _tenant_mapping_response(
    mapping: TenantMapping,
    *,
    source: str = "storage",
    persisted: bool = True,
) -> TenantMappingResponse:
    return TenantMappingResponse(
        id=mapping.id,
        provider=mapping.provider,
        external_scope_type=mapping.external_scope_type,
        external_scope_id=mapping.external_scope_id,
        display_name=mapping.display_name,
        agentflow_tenant=mapping.agentflow_tenant,
        created_at=mapping.created_at,
        updated_at=mapping.updated_at,
        source=source,
        persisted=persisted,
    )


def _tenant_mapping_from_plugin(mapping: PluginTenantMapping) -> TenantMapping:
    display_name = mapping.metadata.get("display_name") if isinstance(mapping.metadata, Mapping) else None
    return TenantMapping(
        id=None,
        provider=mapping.provider,
        external_scope_type=mapping.scope.scope_type,
        external_scope_id=mapping.scope.scope_id,
        display_name=display_name if isinstance(display_name, str) and display_name.strip() else mapping.scope.scope_id,
        agentflow_tenant=mapping.tenant_name,
        created_at=None,
        updated_at=None,
    )


@router.get("/providers", response_model=ScopeProviderListResponse)
async def list_scope_providers(
    _current_principal: AuthenticatedPrincipal = Depends(_require_scope_admin),
) -> ScopeProviderListResponse:
    provider_id = _configured_provider_id("scope_directory")
    if is_builtin_provider(provider_id):
        return ScopeProviderListResponse(providers=[])
    try:
        provider = plugin_registry.get_scope_directory_provider(provider_id)
    except PluginProviderNotFoundError as exc:
        raise _provider_not_found(exc) from exc
    return ScopeProviderListResponse(providers=[_provider_response(provider_id, provider)])


@router.get("/options", response_model=ScopeOptionListResponse)
async def list_scope_options(
    request: Request,
    provider_id: str = Query(..., min_length=1),
    level_id: str | None = Query(None),
    parent_level_id: str | None = Query(None),
    parent_value: str | None = Query(None),
    q: str | None = Query(None),
    query: str | None = Query(None),
    current_principal: AuthenticatedPrincipal = Depends(_require_scope_admin),
) -> ScopeOptionListResponse:
    provider = _get_directory_provider(provider_id)
    if any(value is not None and not value.strip() for value in (parent_level_id, parent_value)):
        raise ApiError(400, ErrorCode.SCOPE_PARENT_INVALID, "Parent scope fields must be non-empty when provided")
    if (parent_level_id is None) != (parent_value is None):
        raise ApiError(
            400, ErrorCode.SCOPE_PARENT_INVALID, "parent_level_id and parent_value must be provided together"
        )

    selected_params = {key: value for key, value in request.query_params.items() if key.startswith("selected_")}
    selected_metadata = {
        key.removeprefix("selected_") + "_id": value
        for key, value in selected_params.items()
        if value and key not in {"selected_query"}
    }
    parent = (
        _scope_ref_from_parts(provider_id=provider_id, scope_type=parent_level_id, scope_id=parent_value)
        if parent_level_id is not None and parent_value is not None
        else None
    )
    principal = _plugin_principal(current_principal, extra_metadata=selected_metadata)
    options = await provider.list_scope_options(principal=principal, parent=parent)
    query_text = q or query
    if not query_text and "selected_query" in selected_params:
        query_text = selected_params["selected_query"]

    items = [
        _scope_option_response(option)
        for option in options
        if (level_id is None or option.ref.scope_type == level_id) and _option_matches_query(option, query_text)
    ]
    return ScopeOptionListResponse(items=items, options=items)


@runtime_router.get("/options", response_model=ScopeOptionListResponse)
async def list_session_scope_options(
    request: Request,
    provider_id: str = Query(..., min_length=1),
    level_id: str | None = Query(None),
    parent_level_id: str = Query(..., min_length=1),
    parent_value: str = Query(..., min_length=1),
    q: str | None = Query(None),
    current_principal: AuthenticatedPrincipal = Depends(_require_scope_directory_reader),
) -> ScopeOptionListResponse:
    """List selectable scopes beneath a parent the session already holds.

    This is the same provider-neutral directory lookup the admin selector
    uses, so no provider vocabulary enters core. A runtime session may only
    enumerate beneath a scope that is already on its own asserted path.
    """

    provider = _get_directory_provider(provider_id)
    parent = _scope_ref_from_parts(provider_id=provider_id, scope_type=parent_level_id, scope_id=parent_value)
    _require_parent_within_session(current_principal, provider_id=provider_id, parent=parent)
    # Carry the session's own levels the way the admin selector carries its
    # selection, so the directory has the ancestry it needs. Core forwards the
    # level names the session already holds and interprets none of them.
    principal = _plugin_principal(
        current_principal,
        extra_metadata=_session_scope_metadata(current_principal),
    )
    try:
        options = await provider.list_scope_options(principal=principal, parent=parent)
    except PluginProviderUnavailableError as exc:
        raise ApiError(
            503, ErrorCode.SCOPE_DIRECTORY_UNAVAILABLE, "Scope directory is temporarily unavailable."
        ) from exc
    items = [
        _scope_option_response(option)
        for option in options
        if (level_id is None or option.ref.scope_type == level_id) and _option_matches_query(option, q)
    ]
    return ScopeOptionListResponse(items=items, options=items)


@router.get("/path", response_model=ScopePathResponse)
async def get_scope_path(
    provider_id: str = Query(..., min_length=1),
    scope_type: str = Query(..., min_length=1),
    scope_id: str = Query(..., min_length=1),
    current_principal: AuthenticatedPrincipal = Depends(_require_scope_admin),
) -> ScopePathResponse:
    scope = _scope_ref_from_parts(provider_id=provider_id, scope_type=scope_type, scope_id=scope_id)
    path, segments, resolved = await _resolve_scope_path(
        provider_id=provider_id,
        scope=scope,
        principal=_plugin_principal(current_principal),
    )
    return _path_response(provider_id=provider_id, scope=scope, path=path, segments=segments, resolved=resolved)


@router.post("/effective-config", response_model=EffectiveConfigResponse)
async def post_effective_config(
    request: EffectiveConfigRequest,
    current_principal: AuthenticatedPrincipal = ScopeAdmin,
    effective_service: ScopedConfigEffectiveService = Depends(get_scoped_config_effective_service),
) -> EffectiveConfigResponse:
    provider_id = _ensure_known_scope_provider(request.provider_id)
    scope = (
        _scope_ref_from_request(request.scope, default_provider_id=provider_id) if request.scope is not None else None
    )
    path = [_scope_ref_from_request(scope_ref, default_provider_id=provider_id) for scope_ref in request.path]
    effective_path = await _resolve_effective_path(
        provider_id=provider_id,
        principal=_plugin_principal(current_principal),
        scope=scope,
        path=path,
    )
    try:
        result = await effective_service.get_effective_config(
            provider=provider_id,
            path=effective_path,
            tenant_baseline=request.tenant_baseline,
        )
    except ValueError as exc:
        raise ApiError(400, ErrorCode.SCOPE_EFFECTIVE_CONFIG_INVALID, str(exc)) from exc
    return _effective_config_response(result)


@router.get("/effective-config", response_model=EffectiveConfigResponse)
async def get_effective_config(
    provider_id: str = Query(..., min_length=1),
    scope_type: str | None = Query(None),
    scope_id: str | None = Query(None),
    current_principal: AuthenticatedPrincipal = Depends(_require_scope_admin),
    effective_service: ScopedConfigEffectiveService = Depends(get_scoped_config_effective_service),
) -> EffectiveConfigResponse:
    if (scope_type is None) != (scope_id is None):
        raise ApiError(400, ErrorCode.SCOPE_REFERENCE_INCOMPLETE, "scope_type and scope_id must be provided together")
    body = EffectiveConfigRequest(
        provider_id=provider_id,
        scope=ScopeRefRequest(scope_type=scope_type, scope_id=scope_id) if scope_type and scope_id else None,
    )
    return await post_effective_config(
        request=body,
        current_principal=current_principal,
        effective_service=effective_service,
    )


@router.get("/overrides", response_model=ScopedConfigOverrideGetResponse)
async def get_scoped_config_override(
    provider_id: str = Query(..., min_length=1),
    scope_type: str = Query(..., min_length=1),
    scope_id: str = Query(..., min_length=1),
    _current_principal: AuthenticatedPrincipal = Depends(_require_scope_admin),
    override_service: ScopedConfigOverrideService = Depends(get_scoped_config_override_service),
) -> ScopedConfigOverrideGetResponse:
    provider_id = _ensure_known_scope_provider(provider_id)
    try:
        override = await override_service.get_override(
            provider=provider_id,
            scope_type=scope_type,
            scope_id=scope_id,
        )
    except ValueError as exc:
        raise ApiError(400, ErrorCode.SCOPE_EFFECTIVE_CONFIG_INVALID, str(exc)) from exc
    return ScopedConfigOverrideGetResponse(
        provider_id=provider_id,
        scope_type=scope_type,
        scope_id=scope_id,
        override=_override_response(override) if override is not None else None,
    )


@router.put("/overrides", response_model=ScopedConfigOverrideResponse)
async def put_scoped_config_override(
    request: ScopedConfigOverrideRequest,
    http_request: Request,
    current_principal: AuthenticatedPrincipal = ScopeAdmin,
    override_service: ScopedConfigOverrideService = Depends(get_scoped_config_override_service),
) -> ScopedConfigOverrideResponse:
    audit = budget_mutation_metadata(current_principal, http_request, reason=request.reason)
    provider_id = _ensure_known_scope_provider(request.provider_id)
    await _require_resolved_scope_leaf(
        provider_id=provider_id,
        scope_type=request.scope_type,
        scope_id=request.scope_id,
        principal=_plugin_principal(current_principal),
        asserted_path=_scope_refs_from_requests(provider_id, request.path),
    )
    try:
        override = await override_service.upsert_override(
            provider=provider_id,
            scope_type=request.scope_type,
            scope_id=request.scope_id,
            override_document=request.override_document,
            expected_lock_version=request.expected_lock_version,
            display_name=request.display_name,
            user_id=current_principal.user_id,
            **audit,
        )
    except AuthorityUnavailable as exc:
        logger.warning(
            "Budget authority unavailable for override save",
            event="admin_scopes.override_save_unavailable",
            exc_info=True,
        )
        raise ApiError(
            503,
            ErrorCode.SCOPE_BUDGET_AUTHORITY_UNAVAILABLE,
            "The budget authority is temporarily unavailable, so the scoped override was not saved. Try again shortly.",
            headers={"Retry-After": "30"},
        ) from exc
    except ScopedConfigConflictError as exc:
        raise ApiError(409, ErrorCode.SCOPE_CONFIG_CONFLICT, str(exc)) from exc
    except PluginProviderUnavailableError as exc:
        raise ApiError(
            503,
            ErrorCode.SCOPE_REFERENCE_VALIDATION_UNAVAILABLE,
            "Scope reference validation is temporarily unavailable.",
        ) from exc
    except ValueError as exc:
        raise ApiError(400, ErrorCode.SCOPE_OVERRIDE_INVALID, str(exc)) from exc
    return _override_response(override)


@router.patch("/overrides/budget", response_model=ScopedConfigOverrideResponse)
async def patch_scoped_budget_override(
    request: ScopedBudgetPatchRequest,
    http_request: Request,
    current_principal: AuthenticatedPrincipal = ScopeAdmin,
    override_service: ScopedConfigOverrideService = Depends(get_scoped_config_override_service),
) -> ScopedConfigOverrideResponse:
    """CAS-patch only the budget section, retaining tools and unrelated settings."""

    audit = budget_mutation_metadata(current_principal, http_request, reason=request.reason)
    provider_id = _ensure_known_scope_provider(request.provider_id)
    await _require_resolved_scope_leaf(
        provider_id=provider_id,
        scope_type=request.scope_type,
        scope_id=request.scope_id,
        principal=_plugin_principal(current_principal),
        asserted_path=_scope_refs_from_requests(provider_id, request.path),
    )
    try:
        override = await override_service.patch_override_section(
            provider=provider_id,
            scope_type=request.scope_type,
            scope_id=request.scope_id,
            section="budget",
            fields=request.fields,
            expected_lock_version=request.expected_lock_version,
            display_name=request.display_name,
            user_id=current_principal.user_id,
            **audit,
        )
    except AuthorityUnavailable as exc:
        logger.warning(
            "Budget authority unavailable for budget patch",
            event="admin_scopes.budget_patch_unavailable",
            exc_info=True,
        )
        raise ApiError(
            503,
            ErrorCode.SCOPE_BUDGET_AUTHORITY_UNAVAILABLE,
            "The budget authority is temporarily unavailable, so the budget change was not saved. Try again shortly.",
            headers={"Retry-After": "30"},
        ) from exc
    except ScopedConfigConflictError as exc:
        raise ApiError(409, ErrorCode.SCOPE_CONFIG_CONFLICT, str(exc)) from exc
    except PluginProviderUnavailableError as exc:
        raise ApiError(
            503,
            ErrorCode.SCOPE_REFERENCE_VALIDATION_UNAVAILABLE,
            "Scope reference validation is temporarily unavailable.",
        ) from exc
    except ValueError as exc:
        raise ApiError(400, ErrorCode.SCOPE_BUDGET_OVERRIDE_INVALID, str(exc)) from exc
    return _override_response(override)


@router.delete("/overrides", response_model=DeleteResponse)
async def delete_scoped_config_override(
    http_request: Request,
    provider_id: str = Query(..., min_length=1),
    scope_type: str = Query(..., min_length=1),
    scope_id: str = Query(..., min_length=1),
    path: list[str] = Query(default_factory=list),
    reason: str = Query(
        default="Administrative scoped configuration removal", min_length=1, max_length=1000, pattern=r"\S"
    ),
    current_principal: AuthenticatedPrincipal = ScopeAdmin,
    override_service: ScopedConfigOverrideService = Depends(get_scoped_config_override_service),
) -> DeleteResponse:
    audit = budget_mutation_metadata(current_principal, http_request, reason=reason)
    provider_id = _ensure_known_scope_provider(provider_id)
    refs = _scope_refs_from_query(provider_id, path)
    # Clearing a row also deletes its registered extension credentials.
    if current_principal.is_runtime_session and any(h.definition.allow_scopes for h in sections().values()):
        _require_session_prefix(current_principal, tuple(refs))
    await _require_resolved_scope_leaf(
        provider_id=provider_id,
        scope_type=scope_type,
        scope_id=scope_id,
        principal=_plugin_principal(current_principal),
        asserted_path=refs,
    )
    try:
        deleted = await override_service.clear_override(
            provider=provider_id,
            scope_type=scope_type,
            scope_id=scope_id,
            user_id=current_principal.user_id,
            **audit,
        )
    except AuthorityUnavailable as exc:
        logger.warning(
            "Budget authority unavailable for override removal",
            event="admin_scopes.override_clear_unavailable",
            exc_info=True,
        )
        raise ApiError(
            503,
            ErrorCode.SCOPE_BUDGET_AUTHORITY_UNAVAILABLE,
            "The budget authority is temporarily unavailable, so the scoped override was not removed. Try again.",
            headers={"Retry-After": "30"},
        ) from exc
    except ValueError as exc:
        raise ApiError(400, ErrorCode.SCOPE_OVERRIDE_INVALID, str(exc)) from exc
    return DeleteResponse(deleted=deleted)


# Request spellings accepted on input; bindings store only the canonical type.
_RESOURCE_TYPE_ALIASES = {"knowledge-base": "knowledge_base"}


async def _canonical_resource_binding_identity(
    *,
    resource_type: str | None,
    resource_id: str | None,
    resolved_path: tuple[ScopeRef, ...],
    allow_unresolved: bool = False,
) -> tuple[str | None, str | None]:
    """Resolve every KB binding operation to the KB's UUID; a KB ``resource_id`` that is not a UUID is a 422."""
    resource_type = _RESOURCE_TYPE_ALIASES.get(resource_type, resource_type) if resource_type is not None else None
    if resource_type != "knowledge_base":
        return resource_type, resource_id
    if resource_id is None:
        return "knowledge_base", None
    try:
        kb_id = str(UUID(resource_id))
    except ValueError as exc:
        raise ApiError(422, ErrorCode.KNOWLEDGE_BASE_ID_INVALID, "Knowledge base resource_id must be a UUID") from exc

    kb = await load_knowledge_base_without_initialization(kb_id)
    if kb is None:
        if allow_unresolved:
            return "knowledge_base", kb_id
        raise ApiError(404, ErrorCode.KNOWLEDGE_BASE_NOT_FOUND, f"Knowledge base '{resource_id}' not found")
    # A descendant may narrow or restore visibility for an inherited KB, but
    # this binding never grants lifecycle authority. Direct KB writes still
    # require exact owner scope in the KB route helpers.
    authority = KnowledgeBaseScopeAuthority(selected_path=resolved_path)
    if not authority.can_read_owner(getattr(kb, "owner_scope", None)):
        if allow_unresolved:
            return "knowledge_base", kb_id
        raise ApiError(404, ErrorCode.KNOWLEDGE_BASE_NOT_FOUND, f"Knowledge base '{resource_id}' not found")
    return "knowledge_base", str(kb.id)


@router.get("/resource-bindings", response_model=ScopedResourceBindingListResponse)
async def list_scoped_resource_bindings(
    provider_id: str = Query(..., min_length=1),
    scope_type: str = Query(..., min_length=1),
    scope_id: str = Query(..., min_length=1),
    resource_type: str | None = Query(None),
    resource_id: str | None = Query(None),
    path: list[str] = Query(default_factory=list),
    current_principal: AuthenticatedPrincipal = Depends(_require_scope_admin),
    binding_service: ScopedResourceBindingService = Depends(get_scoped_resource_binding_service),
) -> ScopedResourceBindingListResponse:
    if resource_id is not None and resource_type is None:
        raise ApiError(
            400, ErrorCode.SCOPE_RESOURCE_TYPE_REQUIRED, "resource_type must be provided when resource_id is provided"
        )
    provider_id = _ensure_known_scope_provider(provider_id)
    resolved_path = await _require_resolved_scope_leaf(
        provider_id=provider_id,
        scope_type=scope_type,
        scope_id=scope_id,
        principal=_plugin_principal(current_principal),
        asserted_path=_scope_refs_from_query(provider_id, path),
    )
    resource_type, resource_id = await _canonical_resource_binding_identity(
        resource_type=resource_type,
        resource_id=resource_id,
        resolved_path=resolved_path,
        allow_unresolved=True,
    )
    try:
        bindings = await binding_service.list_bindings(
            provider=provider_id,
            scope_type=scope_type,
            scope_id=scope_id,
            resource_type=resource_type,
            resource_id=resource_id,
        )
    except ValueError as exc:
        raise ApiError(400, ErrorCode.SCOPE_RESOURCE_BINDING_INVALID, str(exc)) from exc
    items = [_binding_response(binding) for binding in bindings]
    return ScopedResourceBindingListResponse(items=items, bindings=items)


@router.put("/resource-bindings", response_model=ScopedResourceBindingResponse)
async def put_scoped_resource_binding(
    request: ScopedResourceBindingRequest,
    current_principal: AuthenticatedPrincipal = ScopeAdmin,
    binding_service: ScopedResourceBindingService = Depends(get_scoped_resource_binding_service),
) -> ScopedResourceBindingResponse:
    provider_id = _ensure_known_scope_provider(request.provider_id)
    resolved_path = await _require_resolved_scope_leaf(
        provider_id=provider_id,
        scope_type=request.scope_type,
        scope_id=request.scope_id,
        principal=_plugin_principal(current_principal),
        asserted_path=_scope_refs_from_requests(provider_id, request.path),
    )
    resource_type, resource_id = await _canonical_resource_binding_identity(
        resource_type=request.resource_type,
        resource_id=request.resource_id,
        resolved_path=resolved_path,
    )
    assert resource_type is not None and resource_id is not None
    try:
        binding = await binding_service.upsert_binding(
            provider=provider_id,
            scope_type=request.scope_type,
            scope_id=request.scope_id,
            resource_type=resource_type,
            resource_id=resource_id,
            binding_action=request.resolved_binding_action(),
            binding_document=request.binding_document,
            inheritance_policy=request.resolved_inheritance_policy(),
            included_external_scope_ids=request.included_external_scope_ids,
            excluded_external_scope_ids=request.excluded_external_scope_ids,
        )
    except CatalogOwnershipError as exc:
        error_detail = {"code": exc.code, "message": type(exc).message}
        raise ApiError(
            exc.status,
            exc.code,
            legacy_detail_message(error_detail),
            error_detail,
            legacy_detail=error_detail,
        ) from exc
    except PluginProviderUnavailableError as exc:
        raise ApiError(
            503,
            ErrorCode.SCOPE_REFERENCE_VALIDATION_UNAVAILABLE,
            "Scope reference validation is temporarily unavailable.",
        ) from exc
    except ValueError as exc:
        raise ApiError(400, ErrorCode.SCOPE_RESOURCE_BINDING_INVALID, str(exc)) from exc
    return _binding_response(binding)


@router.delete("/resource-bindings", response_model=DeleteResponse)
async def delete_scoped_resource_binding(
    provider_id: str = Query(..., min_length=1),
    scope_type: str = Query(..., min_length=1),
    scope_id: str = Query(..., min_length=1),
    resource_type: str = Query(..., min_length=1),
    resource_id: str = Query(..., min_length=1),
    path: list[str] = Query(default_factory=list),
    current_principal: AuthenticatedPrincipal = ScopeAdmin,
    binding_service: ScopedResourceBindingService = Depends(get_scoped_resource_binding_service),
) -> DeleteResponse:
    provider_id = _ensure_known_scope_provider(provider_id)
    resolved_path = await _require_resolved_scope_leaf(
        provider_id=provider_id,
        scope_type=scope_type,
        scope_id=scope_id,
        principal=_plugin_principal(current_principal),
        asserted_path=_scope_refs_from_query(provider_id, path),
    )
    canonical_resource_type, canonical_resource_id = await _canonical_resource_binding_identity(
        resource_type=resource_type,
        resource_id=resource_id,
        resolved_path=resolved_path,
        allow_unresolved=True,
    )
    assert canonical_resource_type is not None and canonical_resource_id is not None
    try:
        deleted = await binding_service.delete_binding(
            provider=provider_id,
            scope_type=scope_type,
            scope_id=scope_id,
            resource_type=canonical_resource_type,
            resource_id=canonical_resource_id,
        )
    except CatalogOwnershipError as exc:
        error_detail = {"code": exc.code, "message": type(exc).message}
        raise ApiError(
            exc.status,
            exc.code,
            legacy_detail_message(error_detail),
            error_detail,
            legacy_detail=error_detail,
        ) from exc
    except ValueError as exc:
        raise ApiError(400, ErrorCode.SCOPE_RESOURCE_BINDING_INVALID, str(exc)) from exc
    return DeleteResponse(deleted=deleted)


@router.get("/tenant-mappings", response_model=TenantMappingListResponse)
async def list_tenant_mappings(
    provider_id: str | None = Query(None),
    external_scope_type: str | None = Query(None),
    agentflow_tenant: str | None = Query(None),
    _current_principal: AuthenticatedPrincipal = Depends(_require_scope_admin),
    tenant_mapping_service: TenantMappingService = Depends(get_tenant_mapping_service),
) -> TenantMappingListResponse:
    if provider_id is not None:
        provider_id = _ensure_known_scope_provider(provider_id)
    try:
        mappings = await tenant_mapping_service.list_mappings(
            provider=provider_id,
            external_scope_type=external_scope_type,
            agentflow_tenant=agentflow_tenant,
        )
    except ValueError as exc:
        raise ApiError(400, ErrorCode.SCOPE_TENANT_MAPPING_INVALID, str(exc)) from exc
    items = [_tenant_mapping_response(mapping) for mapping in mappings]
    return TenantMappingListResponse(items=items, mappings=items)


@router.put("/tenant-mappings", response_model=TenantMappingResponse)
async def put_tenant_mapping(
    request: TenantMappingRequest,
    _current_principal: AuthenticatedPrincipal = ScopeAdmin,
    tenant_mapping_service: TenantMappingService = Depends(get_tenant_mapping_service),
) -> TenantMappingResponse:
    provider_id = _ensure_known_scope_provider(request.provider_id)
    try:
        mapping = await tenant_mapping_service.upsert_mapping(
            provider=provider_id,
            external_scope_type=request.external_scope_type,
            external_scope_id=request.external_scope_id,
            agentflow_tenant=request.agentflow_tenant,
            display_name=request.display_name,
        )
    except PluginProviderUnavailableError as exc:
        raise ApiError(
            503,
            ErrorCode.SCOPE_REFERENCE_VALIDATION_UNAVAILABLE,
            "Scope reference validation is temporarily unavailable.",
        ) from exc
    except ValueError as exc:
        raise ApiError(400, ErrorCode.SCOPE_TENANT_MAPPING_INVALID, str(exc)) from exc
    return _tenant_mapping_response(mapping)


@router.post("/tenant-mappings/provision", response_model=TenantMappingResponse)
async def provision_tenant_mapping(
    request: TenantMappingRequest,
    current_principal: AuthenticatedPrincipal = ScopeAdmin,
    tenant_mapping_service: TenantMappingService = Depends(get_tenant_mapping_service),
) -> TenantMappingResponse:
    return await put_tenant_mapping(
        request=request,
        _current_principal=current_principal,
        tenant_mapping_service=tenant_mapping_service,
    )


@router.post("/tenant-mappings/resolve", response_model=TenantMappingResponse)
async def resolve_tenant_mapping(
    request: TenantMappingResolveRequest,
    current_principal: AuthenticatedPrincipal = ScopeAdmin,
    tenant_mapping_service: TenantMappingService = Depends(get_tenant_mapping_service),
) -> TenantMappingResponse:
    provider = _get_tenant_mapping_provider(request.provider_id)
    scope = (
        _scope_ref_from_parts(provider_id=request.provider_id, scope_type=request.scope_type, scope_id=request.scope_id)
        if request.scope_type is not None and request.scope_id is not None
        else None
    )
    mapping = await provider.resolve_tenant_mapping(principal=_plugin_principal(current_principal), scope=scope)
    if mapping is None:
        raise ApiError(404, ErrorCode.SCOPE_TENANT_MAPPING_NOT_FOUND, "Tenant mapping could not be resolved.")

    storage_mapping = _tenant_mapping_from_plugin(mapping)
    if not request.persist:
        return _tenant_mapping_response(storage_mapping, source="provider", persisted=False)

    try:
        persisted = await tenant_mapping_service.upsert_mapping(
            provider=storage_mapping.provider,
            external_scope_type=storage_mapping.external_scope_type,
            external_scope_id=storage_mapping.external_scope_id,
            agentflow_tenant=storage_mapping.agentflow_tenant,
            display_name=storage_mapping.display_name,
        )
    except PluginProviderUnavailableError as exc:
        raise ApiError(
            503,
            ErrorCode.SCOPE_REFERENCE_VALIDATION_UNAVAILABLE,
            "Scope reference validation is temporarily unavailable.",
        ) from exc
    except ValueError as exc:
        raise ApiError(400, ErrorCode.SCOPE_TENANT_MAPPING_INVALID, str(exc)) from exc
    return _tenant_mapping_response(persisted, source="provider", persisted=True)


@router.delete("/tenant-mappings", response_model=DeleteResponse)
async def delete_tenant_mapping(
    provider_id: str = Query(..., min_length=1),
    external_scope_type: str = Query(..., min_length=1),
    external_scope_id: str = Query(..., min_length=1),
    _current_principal: AuthenticatedPrincipal = ScopeAdmin,
    tenant_mapping_service: TenantMappingService = Depends(get_tenant_mapping_service),
) -> DeleteResponse:
    provider_id = _ensure_known_scope_provider(provider_id)
    try:
        deleted = await tenant_mapping_service.delete_mapping(
            provider=provider_id,
            external_scope_type=external_scope_type,
            external_scope_id=external_scope_id,
        )
    except ValueError as exc:
        raise ApiError(400, ErrorCode.SCOPE_TENANT_MAPPING_INVALID, str(exc)) from exc
    return DeleteResponse(deleted=deleted)


class ExtensionSettingsView(BaseModel):
    version: int
    sections: list[dict[str, Any]]


class ExtensionSettingsEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    section: str
    version: int = Field(ge=0)
    changes: dict[str, Any] = Field(repr=False)


def _require_session_prefix(principal: AuthenticatedPrincipal, path: tuple[ScopeRef, ...]) -> None:
    if not principal.is_runtime_session:
        return
    try:
        prefix = verified_scope_path(principal)
    except (KeyError, TypeError, ValueError):
        prefix = ()
    if not prefix or path[: len(prefix)] != prefix:
        raise ApiError(
            403,
            ErrorCode.SCOPE_SESSION_HIERARCHY_FORBIDDEN,
            "Scope management is limited to this session's scope and its descendants.",
        )


async def _settings_target(
    principal: AuthenticatedPrincipal = ScopeAdmin,
    provider_id: str | None = None,
    path: list[str] = Query(default_factory=list),
) -> tuple[ScopeRef, ...]:
    if provider_id is None and not path:
        _require_session_prefix(principal, ())
        return (TENANT,)
    if not provider_id or provider_id == TENANT.provider or not path:
        raise ApiError(400, ErrorCode.SCOPE_PATH_INVALID, "Select an exact scope.")
    refs = _scope_refs_from_query(_ensure_known_scope_provider(provider_id), path)
    _require_session_prefix(principal, tuple(refs))
    leaf = refs[-1]
    resolved = await _require_resolved_scope_leaf(
        provider_id=provider_id,
        scope_type=leaf.scope_type,
        scope_id=leaf.scope_id,
        principal=_plugin_principal(principal),
        asserted_path=refs,
    )
    return resolved


@router.get("/extension-settings", include_in_schema=False)
async def get_extension_settings(
    target: Annotated[tuple[ScopeRef, ...], Depends(_settings_target)],
) -> ExtensionSettingsView:
    return ExtensionSettingsView.model_validate(await describe_settings(target[-1], parents=target[:-1]))


@router.patch("/extension-settings", include_in_schema=False)
async def patch_extension_settings(
    request: Request,
    target: Annotated[tuple[ScopeRef, ...], Depends(_settings_target)],
    principal: AuthenticatedPrincipal = ScopeAdmin,
) -> dict[str, int]:
    # Never feed a write-only payload through validation handlers that include rejected input.
    try:
        edit = ExtensionSettingsEdit.model_validate(await request.json())
        handler = sections().get(edit.section)
        if handler is None:
            raise ValueError("Unknown section")
        version = await save_settings(handler, target[-1], edit.version, edit.changes, principal)
    except ScopedConfigConflictError:
        raise ApiError(409, ErrorCode.SCOPE_CONFIG_CONFLICT, "Reload before saving.") from None
    except InvalidSettings as exc:
        raise ApiError(400, ErrorCode.SCOPE_OVERRIDE_INVALID, str(exc), {"fields": {**exc.errors}}) from None
    except ValueError:
        raise ApiError(400, ErrorCode.SCOPE_OVERRIDE_INVALID, "Unable to save these settings.") from None
    return {"version": version}
