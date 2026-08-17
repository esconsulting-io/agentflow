"""Generic tenant-admin APIs for plugin-backed external scopes."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.endpoints.principal_guards import require_tenant_admin_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal
from config import settings as config_settings
from framework.plugins.contracts import (
    AuthPrincipal,
    ScopeOption,
    ScopePath,
    ScopeRef,
    TenantMapping as PluginTenantMapping,
)
from framework.plugins.registry import (
    DEFAULT_PROVIDER_ID,
    NOOP_PROVIDER_ID,
    PluginProviderNotFoundError,
    plugin_registry,
)
from framework.services.scoped_config_effective_service import (
    EffectiveConfigSource,
    EffectiveScopedConfig,
    ScopedConfigEffectiveService,
)
from framework.services.scoped_config_override_service import ScopedConfigOverride, ScopedConfigOverrideService
from framework.services.scoped_resource_binding_service import ScopedResourceBinding, ScopedResourceBindingService
from framework.services.tenant_mapping_service import TenantMapping, TenantMappingService

router = APIRouter(prefix="/admin/scopes", tags=["admin-scopes"])

_ADMIN_DETAIL = "Tenant admin permission required for scope administration."
_EMPTY_PROVIDER_IDS = {DEFAULT_PROVIDER_ID, NOOP_PROVIDER_ID}


class ScopeLevelResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    label: str
    description: str | None = None
    parent_level_id: str | None = None
    required: bool = True
    placeholder: str | None = None
    search_placeholder: str | None = None
    empty_label: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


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


class ScopeRefRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str | None = None
    provider_id: str | None = None
    scope_type: str
    scope_id: str

    @model_validator(mode="after")
    def _validate_provider_aliases(self) -> ScopeRefRequest:
        if self.provider is not None and self.provider_id is not None and self.provider != self.provider_id:
            raise ValueError("provider and provider_id must match when both are provided")
        return self


class EffectiveConfigRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_id: str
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

    provider_id: str
    scope_type: str
    scope_id: str
    resource_type: str
    resource_id: str
    binding_action: str | None = None
    binding_document: dict[str, Any] = Field(default_factory=dict)
    inheritance_policy: str | None = None
    binding: str | None = None
    action: str | None = None
    included_external_scope_ids: list[str] = Field(default_factory=list)
    excluded_external_scope_ids: list[str] = Field(default_factory=list)

    def resolved_binding_action(self) -> str:
        return self.binding_action or self.action or self.binding or "add"

    def resolved_inheritance_policy(self) -> str:
        return self.inheritance_policy or "inherit"


class ScopedResourceBindingListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[ScopedResourceBindingResponse]
    bindings: list[ScopedResourceBindingResponse]


class EffectiveConfigResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_id: str
    path: list[ScopeRefResponse]
    config: dict[str, Any]
    sources: list[EffectiveConfigSourceResponse]
    resource_bindings: list[ScopedResourceBindingResponse]


class ScopedConfigOverrideRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_id: str
    scope_type: str
    scope_id: str
    override_document: dict[str, Any]
    display_name: str | None = None

    @field_validator("display_name", mode="before")
    @classmethod
    def _blank_display_name(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip() or None
        return value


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


class ScopedConfigOverrideGetResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_id: str
    scope_type: str
    scope_id: str
    override: ScopedConfigOverrideResponse | None


class TenantMappingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_id: str
    external_scope_type: str
    external_scope_id: str
    agentflow_tenant: str
    display_name: str | None = None

    @field_validator("display_name", mode="before")
    @classmethod
    def _blank_display_name(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip() or None
        return value


class TenantMappingResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_id: str
    scope_type: str | None = None
    scope_id: str | None = None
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


def _titleize(value: str) -> str:
    return " ".join(part.capitalize() for part in value.replace("_", "-").replace(":", "-").split("-") if part) or value


def _plugin_principal(
    current_principal: AuthenticatedPrincipal,
    *,
    extra_metadata: Mapping[str, Any] | None = None,
) -> AuthPrincipal:
    principal_type = current_principal.principal_type
    if principal_type == "system":
        raise ValueError("system principals cannot be exposed to installation plugins")
    metadata = {
        "auth0_client_id": current_principal.auth0_client_id,
        "account_id": current_principal.account_id,
        "authorized_account_id": current_principal.authorized_account_id,
        "parent_account_id": current_principal.parent_account_id,
        "root_account_id": current_principal.root_account_id,
        "account_type": current_principal.account_type,
        "role": current_principal.role,
        "deployment_env": current_principal.deployment_env,
        "credential_identity": (
            current_principal.credential_identity.model_dump(mode="json", exclude_computed_fields=True)
            if current_principal.credential_identity is not None
            else None
        ),
    }
    metadata.update({key: value for key, value in (extra_metadata or {}).items() if value is not None})
    return AuthPrincipal(
        provider=current_principal.identity.provider,
        issuer=current_principal.identity.issuer,
        subject=current_principal.identity.subject,
        principal_type=principal_type,
        tenant_name=current_principal.tenant_name,
        tenant_id=current_principal.tenant_name,
        user_id=current_principal.user_id,
        email=current_principal.email,
        display_name=current_principal.name,
        scopes=tuple(current_principal.token_scopes or []),
        claims=dict(current_principal.token_claims or {}),
        metadata=metadata,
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
        if provider_id not in _EMPTY_PROVIDER_IDS
    }


def _ensure_selected_provider(provider_id: str, *, kind: str) -> str:
    configured_provider_id = _configured_provider_id(kind)
    normalized_provider_id = provider_id.strip()
    if not normalized_provider_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="provider_id must be non-empty")
    if configured_provider_id in _EMPTY_PROVIDER_IDS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"No {kind} provider is configured.")
    if normalized_provider_id != configured_provider_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Provider {normalized_provider_id!r} is not the configured {kind} provider.",
        )
    return normalized_provider_id


def _ensure_known_scope_provider(provider_id: str) -> str:
    normalized_provider_id = provider_id.strip()
    if not normalized_provider_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="provider_id must be non-empty")
    configured_ids = _configured_scope_provider_ids()
    if configured_ids and normalized_provider_id not in configured_ids:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Provider {normalized_provider_id!r} is not configured for scope administration.",
        )
    return normalized_provider_id


def _provider_not_found(exc: PluginProviderNotFoundError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))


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
    return ScopeRef(provider=provider_id, scope_type=scope_type, scope_id=scope_id)


def _scope_ref_from_request(ref: ScopeRefRequest, *, default_provider_id: str) -> ScopeRef:
    provider_id = ref.provider_id or ref.provider or default_provider_id
    return _scope_ref_from_parts(provider_id=provider_id, scope_type=ref.scope_type, scope_id=ref.scope_id)


def _mapping_get(raw: object, keys: tuple[str, ...]) -> Any:
    if isinstance(raw, Mapping):
        for key in keys:
            if key in raw:
                return raw[key]
        return None
    for key in keys:
        value = getattr(raw, key, None)
        if value is not None:
            return value
    return None


def _string_value(raw: object, keys: tuple[str, ...]) -> str | None:
    value = _mapping_get(raw, keys)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _bool_value(raw: object, keys: tuple[str, ...]) -> bool | None:
    value = _mapping_get(raw, keys)
    return value if isinstance(value, bool) else None


def _dict_value(raw: object, keys: tuple[str, ...]) -> dict[str, Any]:
    value = _mapping_get(raw, keys)
    return dict(value) if isinstance(value, Mapping) else {}


def _provider_metadata(provider: object) -> dict[str, Any]:
    metadata = getattr(provider, "metadata", None)
    if isinstance(metadata, Mapping):
        return dict(metadata)
    provider_metadata = getattr(provider, "provider_metadata", None)
    if isinstance(provider_metadata, Mapping):
        return dict(provider_metadata)
    return {}


def _coerce_scope_level(raw: object) -> ScopeLevelResponse | None:
    if isinstance(raw, str):
        level_id = raw.strip()
        if not level_id:
            return None
        return ScopeLevelResponse(id=level_id, label=_titleize(level_id))

    level_id = _string_value(raw, ("id", "level_id", "scope_type", "type", "key", "name"))
    if level_id is None:
        return None
    label = _string_value(raw, ("label", "display_label", "display_name", "name")) or _titleize(level_id)
    required = _bool_value(raw, ("required", "is_required"))
    return ScopeLevelResponse(
        id=level_id,
        label=label,
        description=_string_value(raw, ("description", "summary")),
        parent_level_id=_string_value(raw, ("parent_level_id", "parent_level", "parent_id")),
        required=required if required is not None else True,
        placeholder=_string_value(raw, ("placeholder",)),
        search_placeholder=_string_value(raw, ("search_placeholder", "search_placeholder_text")),
        empty_label=_string_value(raw, ("empty_label",)),
        metadata=_dict_value(raw, ("metadata",)),
    )


def _provider_levels(provider: object) -> list[ScopeLevelResponse]:
    raw_levels = getattr(provider, "scope_levels", None)
    if raw_levels is None:
        raw_levels = getattr(provider, "levels", None)
    if raw_levels is None:
        metadata = _provider_metadata(provider)
        raw_levels = metadata.get("scope_levels") or metadata.get("levels")

    if isinstance(raw_levels, list | tuple):
        levels = [_coerce_scope_level(raw_level) for raw_level in raw_levels]
        return [level for level in levels if level is not None] or [
            ScopeLevelResponse(id="scope", label="Scope", required=True)
        ]

    return [ScopeLevelResponse(id="scope", label="Scope", required=True)]


def _provider_response(provider_id: str, provider: object) -> ScopeProviderResponse:
    metadata = _provider_metadata(provider)
    label = (
        _string_value(provider, ("label", "display_label", "display_name", "name"))
        or _string_value(metadata, ("label", "display_label", "display_name", "name"))
        or _titleize(provider_id)
    )
    description = _string_value(provider, ("description", "summary")) or _string_value(
        metadata, ("description", "summary")
    )
    return ScopeProviderResponse(
        id=provider_id,
        provider_id=provider_id,
        label=label,
        display_name=label,
        description=description,
        levels=_provider_levels(provider),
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
    scope_path = await resolver.resolve_scope_path(principal=principal, scope=scope)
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
    if provider_id in _EMPTY_PROVIDER_IDS:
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
    if (parent_level_id is None) != (parent_value is None):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="parent_level_id and parent_value must be provided together",
        )

    selected_params = {key: value for key, value in request.query_params.items() if key.startswith("selected_")}
    selected_metadata = {
        key.removeprefix("selected_") + "_id": value
        for key, value in selected_params.items()
        if value and key not in {"selected_query"}
    }
    parent = (
        ScopeRef(provider=provider_id, scope_type=parent_level_id, scope_id=parent_value)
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


@router.get("/path", response_model=ScopePathResponse)
async def get_scope_path(
    provider_id: str = Query(..., min_length=1),
    scope_type: str = Query(..., min_length=1),
    scope_id: str = Query(..., min_length=1),
    current_principal: AuthenticatedPrincipal = Depends(_require_scope_admin),
) -> ScopePathResponse:
    scope = ScopeRef(provider=provider_id, scope_type=scope_type, scope_id=scope_id)
    path, segments, resolved = await _resolve_scope_path(
        provider_id=provider_id,
        scope=scope,
        principal=_plugin_principal(current_principal),
    )
    return _path_response(provider_id=provider_id, scope=scope, path=path, segments=segments, resolved=resolved)


@router.post("/effective-config", response_model=EffectiveConfigResponse)
async def post_effective_config(
    request: EffectiveConfigRequest,
    current_principal: AuthenticatedPrincipal = Depends(_require_scope_admin),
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
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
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
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="scope_type and scope_id must be provided together",
        )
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
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return ScopedConfigOverrideGetResponse(
        provider_id=provider_id,
        scope_type=scope_type,
        scope_id=scope_id,
        override=_override_response(override) if override is not None else None,
    )


@router.put("/overrides", response_model=ScopedConfigOverrideResponse)
async def put_scoped_config_override(
    request: ScopedConfigOverrideRequest,
    current_principal: AuthenticatedPrincipal = Depends(_require_scope_admin),
    override_service: ScopedConfigOverrideService = Depends(get_scoped_config_override_service),
) -> ScopedConfigOverrideResponse:
    provider_id = _ensure_known_scope_provider(request.provider_id)
    try:
        override = await override_service.upsert_override(
            provider=provider_id,
            scope_type=request.scope_type,
            scope_id=request.scope_id,
            override_document=request.override_document,
            display_name=request.display_name,
            user_id=current_principal.user_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return _override_response(override)


@router.delete("/overrides", response_model=DeleteResponse)
async def delete_scoped_config_override(
    provider_id: str = Query(..., min_length=1),
    scope_type: str = Query(..., min_length=1),
    scope_id: str = Query(..., min_length=1),
    _current_principal: AuthenticatedPrincipal = Depends(_require_scope_admin),
    override_service: ScopedConfigOverrideService = Depends(get_scoped_config_override_service),
) -> DeleteResponse:
    provider_id = _ensure_known_scope_provider(provider_id)
    try:
        deleted = await override_service.clear_override(
            provider=provider_id,
            scope_type=scope_type,
            scope_id=scope_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return DeleteResponse(deleted=deleted)


@router.get("/resource-bindings", response_model=ScopedResourceBindingListResponse)
async def list_scoped_resource_bindings(
    provider_id: str = Query(..., min_length=1),
    scope_type: str = Query(..., min_length=1),
    scope_id: str = Query(..., min_length=1),
    resource_type: str | None = Query(None),
    resource_id: str | None = Query(None),
    _current_principal: AuthenticatedPrincipal = Depends(_require_scope_admin),
    binding_service: ScopedResourceBindingService = Depends(get_scoped_resource_binding_service),
) -> ScopedResourceBindingListResponse:
    if resource_id is not None and resource_type is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="resource_type must be provided when resource_id is provided",
        )
    provider_id = _ensure_known_scope_provider(provider_id)
    try:
        bindings = await binding_service.list_bindings(
            provider=provider_id,
            scope_type=scope_type,
            scope_id=scope_id,
            resource_type=resource_type,
            resource_id=resource_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    items = [_binding_response(binding) for binding in bindings]
    return ScopedResourceBindingListResponse(items=items, bindings=items)


@router.put("/resource-bindings", response_model=ScopedResourceBindingResponse)
async def put_scoped_resource_binding(
    request: ScopedResourceBindingRequest,
    _current_principal: AuthenticatedPrincipal = Depends(_require_scope_admin),
    binding_service: ScopedResourceBindingService = Depends(get_scoped_resource_binding_service),
) -> ScopedResourceBindingResponse:
    provider_id = _ensure_known_scope_provider(request.provider_id)
    try:
        binding = await binding_service.upsert_binding(
            provider=provider_id,
            scope_type=request.scope_type,
            scope_id=request.scope_id,
            resource_type=request.resource_type,
            resource_id=request.resource_id,
            binding_action=request.resolved_binding_action(),
            binding_document=request.binding_document,
            inheritance_policy=request.resolved_inheritance_policy(),
            included_external_scope_ids=request.included_external_scope_ids,
            excluded_external_scope_ids=request.excluded_external_scope_ids,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return _binding_response(binding)


@router.delete("/resource-bindings", response_model=DeleteResponse)
async def delete_scoped_resource_binding(
    provider_id: str = Query(..., min_length=1),
    scope_type: str = Query(..., min_length=1),
    scope_id: str = Query(..., min_length=1),
    resource_type: str = Query(..., min_length=1),
    resource_id: str = Query(..., min_length=1),
    _current_principal: AuthenticatedPrincipal = Depends(_require_scope_admin),
    binding_service: ScopedResourceBindingService = Depends(get_scoped_resource_binding_service),
) -> DeleteResponse:
    provider_id = _ensure_known_scope_provider(provider_id)
    try:
        deleted = await binding_service.delete_binding(
            provider=provider_id,
            scope_type=scope_type,
            scope_id=scope_id,
            resource_type=resource_type,
            resource_id=resource_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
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
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    items = [_tenant_mapping_response(mapping) for mapping in mappings]
    return TenantMappingListResponse(items=items, mappings=items)


@router.put("/tenant-mappings", response_model=TenantMappingResponse)
async def put_tenant_mapping(
    request: TenantMappingRequest,
    _current_principal: AuthenticatedPrincipal = Depends(_require_scope_admin),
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
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return _tenant_mapping_response(mapping)


@router.post("/tenant-mappings/provision", response_model=TenantMappingResponse)
async def provision_tenant_mapping(
    request: TenantMappingRequest,
    current_principal: AuthenticatedPrincipal = Depends(_require_scope_admin),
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
    current_principal: AuthenticatedPrincipal = Depends(_require_scope_admin),
    tenant_mapping_service: TenantMappingService = Depends(get_tenant_mapping_service),
) -> TenantMappingResponse:
    provider = _get_tenant_mapping_provider(request.provider_id)
    scope = (
        ScopeRef(provider=request.provider_id, scope_type=request.scope_type, scope_id=request.scope_id)
        if request.scope_type is not None and request.scope_id is not None
        else None
    )
    mapping = await provider.resolve_tenant_mapping(principal=_plugin_principal(current_principal), scope=scope)
    if mapping is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant mapping could not be resolved.")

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
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return _tenant_mapping_response(persisted, source="provider", persisted=True)


@router.delete("/tenant-mappings", response_model=DeleteResponse)
async def delete_tenant_mapping(
    provider_id: str = Query(..., min_length=1),
    external_scope_type: str = Query(..., min_length=1),
    external_scope_id: str = Query(..., min_length=1),
    _current_principal: AuthenticatedPrincipal = Depends(_require_scope_admin),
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
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return DeleteResponse(deleted=deleted)
