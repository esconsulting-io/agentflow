"""Generic runtime authentication exchange endpoints."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, replace
from datetime import datetime, timezone
import time
from typing import Any
import uuid

from fastapi import APIRouter, Body, Depends, HTTPException, Request, status
from fastapi.encoders import jsonable_encoder
import jwt
from pydantic import BaseModel, ConfigDict, Field

from app.endpoints.principal_guards import (
    AGENT_IDENTITY_WRITE_SCOPE,
    BRANDING_WRITE_SCOPE,
    MACHINE_TENANT_ADMIN_SCOPE,
    scope_values_include_scope,
)
from app.middleware.auth0_middleware import (
    RUNTIME_SESSION_TOKEN_USE,
    AuthenticatedPrincipal,
    _runtime_session_audiences,
    _runtime_session_issuers,
    _runtime_session_secret,
    get_current_principal,
)
import config.settings as config_settings
from framework.budget import BudgetContext
from framework.database.connection import get_database, tenant_context, validate_tenant_name
from framework.execution.scoped_runtime import validate_runtime_effective_config
from framework.extensions.budget_context import resolve_budget_context
from framework.identity.principal import PrincipalRef, extract_standard_profile_name
from framework.knowledge_bases.registry import list_unbound_knowledge_base_ids
from framework.logging.enhanced_logger import get_logger
from framework.plugins.contracts import (
    AuthPrincipal,
    PluginProviderUnavailableError,
    ScopePath,
    ScopeRef,
    TenantMapping,
    ValidatedScopePathResolver,
)
from framework.plugins.registry import PluginProviderNotFoundError, plugin_registry
from framework.services.scoped_config_effective_service import (
    EffectiveResourceBinding,
    EffectiveScopedConfig,
    ScopedConfigEffectiveService,
)

logger = get_logger()

router = APIRouter(tags=["auth"])

DEFAULT_RUNTIME_SESSION_SCOPES = ("agentflow:conversations", "agentflow:agent:chat")
RuntimeKnowledgeBaseCatalogLoader = Callable[[], Awaitable[list[str]]]


def get_runtime_knowledge_base_catalog_loader() -> RuntimeKnowledgeBaseCatalogLoader:
    async def load() -> list[str]:
        return await list_unbound_knowledge_base_ids(await get_database())

    return load


class RuntimeScopeRefRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    provider: str | None = None
    scope_type: str = Field(alias="scopeType")
    scope_id: str = Field(alias="scopeId")

    def to_scope_ref(self, *, default_provider: str) -> ScopeRef:
        return ScopeRef(
            provider=(self.provider or default_provider).strip(),
            scope_type=self.scope_type,
            scope_id=self.scope_id,
        )


class RuntimeAuthExchangeRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    token: str | None = None
    scope: RuntimeScopeRefRequest | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    sessionFamily: uuid.UUID | None = None


class RuntimeAuthExchangeResponse(BaseModel):
    accessToken: str
    tokenType: str = "Bearer"
    expiresAt: int
    scope: str
    tenant: str
    accountId: str | None = None
    authenticated: bool = True
    capabilities: dict[str, bool]
    scopedContext: dict[str, Any]
    sessionFamily: uuid.UUID


async def get_scoped_config_effective_service() -> ScopedConfigEffectiveService:
    return ScopedConfigEffectiveService()


def runtime_scoped_context_from_principal(principal: AuthenticatedPrincipal) -> dict[str, Any]:
    """Return runtime scope/config metadata from an authenticated principal."""
    if isinstance(principal.runtime_context, dict) and principal.runtime_context:
        return dict(principal.runtime_context)
    token_claims = getattr(principal, "token_claims", {}) or {}
    runtime_context = token_claims.get("runtime") if isinstance(token_claims, dict) else None
    return dict(runtime_context) if isinstance(runtime_context, dict) else {}


def _bearer_token(request: Request) -> str | None:
    authorization = request.headers.get("Authorization", "")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def _headers_dict(headers: Mapping[str, str]) -> dict[str, str]:
    return {str(key): str(value) for key, value in headers.items()}


def _metadata_from_body(body: RuntimeAuthExchangeRequest) -> dict[str, Any]:
    metadata = dict(body.metadata or {})
    for key, value in (body.model_extra or {}).items():
        if value is not None:
            metadata.setdefault(key, value)
    return metadata


def _scope_string(scopes: tuple[str, ...]) -> str:
    return " ".join(scope for scope in scopes if scope)


def _session_scopes(principal: AuthPrincipal) -> tuple[str, ...]:
    raw_scopes = config_settings.settings.AGENTFLOW_RUNTIME_SESSION_SCOPES
    scopes = tuple(item for item in str(raw_scopes or "").split() if item)
    if not scopes:
        scopes = DEFAULT_RUNTIME_SESSION_SCOPES
    return tuple(dict.fromkeys(scopes))


def _runtime_session_ttl_seconds() -> int:
    ttl = config_settings.settings.AGENTFLOW_RUNTIME_SESSION_TTL_SECONDS
    return min(3600, max(60, int(ttl)))


def _account_id(principal: AuthPrincipal, scope_path: ScopePath | None) -> str | None:
    if scope_path is not None:
        return scope_path.leaf.scope_id
    if principal.tenant_id:
        return principal.tenant_id
    return None


def _runtime_principal_metadata(principal: AuthPrincipal) -> dict[str, Any]:
    """Return provider metadata that is safe to embed in a browser session.

    The provider declares which of its own metadata keys are public. Core does
    not interpret provider vocabulary, so a provider that declares nothing
    exposes nothing rather than inheriting another provider's allowlist.
    """
    metadata = dict(principal.metadata or {})
    return {key: metadata[key] for key in principal.public_metadata_keys if key in metadata}


def _principal_payload(principal: AuthPrincipal) -> dict[str, Any]:
    name = _principal_profile(principal)
    return jsonable_encoder(
        {
            "provider": principal.provider,
            "issuer": principal.issuer,
            "subject": principal.subject,
            "principalType": principal.principal_type,
            "tenantName": principal.tenant_name,
            "tenantId": principal.tenant_id,
            "userId": principal.user_id,
            "email": principal.email,
            "displayName": name,
            "scopes": list(principal.scopes),
            "metadata": _runtime_principal_metadata(principal),
        }
    )


def _principal_profile(principal: AuthPrincipal) -> str | None:
    return principal.display_name or extract_standard_profile_name(principal.claims)


def _scope_ref_payload(ref: ScopeRef) -> dict[str, Any]:
    return {
        "provider": ref.provider,
        "scopeType": ref.scope_type,
        "scopeId": ref.scope_id,
    }


def _scope_path_payload(path: ScopePath | None) -> list[dict[str, Any]]:
    if path is None:
        return []
    return [
        jsonable_encoder(
            {
                **_scope_ref_payload(segment.ref),
                "displayName": segment.display_name,
                "description": segment.description,
                "parent": _scope_ref_payload(segment.parent_ref) if segment.parent_ref is not None else None,
                "metadata": dict(segment.metadata or {}),
            }
        )
        for segment in path.segments
    ]


def _budget_context_payload(context: BudgetContext) -> dict[str, Any]:
    payload = context.model_dump(
        mode="json",
        by_alias=True,
        exclude_none=True,
        exclude={"override_path", "allowance_override_scope"},
    )
    payload["overridePath"] = [_scope_ref_payload(ref) for ref in context.override_path]
    if context.allowance_override_scope is not None:
        payload["allowanceOverrideScope"] = _scope_ref_payload(context.allowance_override_scope)
    return payload


def _tenant_mapping_payload(mapping: TenantMapping | None) -> dict[str, Any] | None:
    if mapping is None:
        return None
    return jsonable_encoder(
        {
            "provider": mapping.provider,
            "scope": _scope_ref_payload(mapping.scope),
            "tenant": mapping.tenant_name,
            "tenantId": mapping.tenant_id,
            "metadata": dict(mapping.metadata or {}),
        }
    )


def _effective_config_payload(effective_config: EffectiveScopedConfig | None) -> dict[str, Any] | None:
    if effective_config is None:
        return None
    try:
        validated_config = validate_runtime_effective_config(effective_config.config)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Runtime effective config violates the settings contract.",
        ) from exc
    governed_resource_types = {binding.resource_type for binding in effective_config.resource_bindings}
    if effective_config.path:
        governed_resource_types.add("knowledge_base")
    has_resource_binding_policy = bool(governed_resource_types)
    return jsonable_encoder(
        {
            "provider": effective_config.provider,
            "path": [_scope_ref_payload(ref) for ref in effective_config.path],
            "config": validated_config,
            "sources": [asdict(source) for source in effective_config.sources],
            "resourceBindings": [asdict(binding) for binding in effective_config.resource_bindings],
            "resourceBindingSources": [asdict(source) for source in effective_config.resource_binding_sources],
            "effectiveResourceBindings": (
                [asdict(binding) for binding in effective_config.effective_resource_bindings]
                if has_resource_binding_policy
                else None
            ),
            "governedResourceTypes": (sorted(governed_resource_types) if has_resource_binding_policy else None),
            "resourceDecisions": [
                asdict(decision) | {"registered": decision.registered}
                for decision in effective_config.resource_decisions
            ],
            "toolDecisions": [
                asdict(decision) for decision in effective_config.resource_decisions if decision.resource_type == "tool"
            ],
        }
    )


def _capabilities(scopes: tuple[str, ...]) -> dict[str, bool]:
    scope_set = set(scopes)
    has_all = "agentflow:*" in scope_set
    can_manage_tenant = has_all or MACHINE_TENANT_ADMIN_SCOPE in scope_set
    return {
        "canManageTenant": can_manage_tenant,
        "canManageBranding": can_manage_tenant or scope_values_include_scope(scopes, BRANDING_WRITE_SCOPE),
        "canManageAgentIdentity": can_manage_tenant or scope_values_include_scope(scopes, AGENT_IDENTITY_WRITE_SCOPE),
        "canChat": has_all or "agentflow:agent:chat" in scope_set,
        "canUseConversations": has_all or "agentflow:conversations" in scope_set,
    }


def _session_principal_type(principal: AuthPrincipal) -> str:
    return "machine" if principal.principal_type in {"machine", "service"} else "user"


def _http_unavailable_from_provider_error(exc: Exception) -> HTTPException:
    logger.error(f"Runtime auth provider configuration failed: {exc}", exc_info=True)
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Runtime authentication provider is not available.",
    )


def _looks_like_provider_configuration_error(exc: Exception) -> bool:
    error_name = type(exc).__name__.lower()
    message = str(exc).lower()
    return (
        "config" in error_name or "not configured" in message or "configuration" in message or " is required" in message
    )


async def _authenticate_runtime_principal(
    *,
    request: Request,
    body: RuntimeAuthExchangeRequest,
    metadata: dict[str, Any],
) -> AuthPrincipal:
    provider_id = config_settings.AGENTFLOW_RUNTIME_AUTH_PROVIDER
    try:
        provider = plugin_registry.get_runtime_auth_provider(provider_id)
    except PluginProviderNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc

    token = (body.token or _bearer_token(request) or "").strip() or None
    try:
        principal = await provider.authenticate(
            token=token,
            headers=_headers_dict(request.headers),
            metadata=metadata,
        )
    except HTTPException:
        raise
    except RuntimeError as exc:
        if _looks_like_provider_configuration_error(exc):
            raise _http_unavailable_from_provider_error(exc) from exc
        logger.warning(f"Runtime authentication failed: {exc}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Runtime authentication failed.",
        ) from exc
    except Exception as exc:
        logger.warning(f"Runtime authentication failed: {exc}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Runtime authentication failed.",
        ) from exc

    if principal is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Runtime authentication failed.",
        )
    return principal


async def _resolve_runtime_context(
    *,
    principal: AuthPrincipal,
    requested_scope: ScopeRef | None,
    effective_service: ScopedConfigEffectiveService,
    knowledge_base_catalog_loader: RuntimeKnowledgeBaseCatalogLoader,
) -> tuple[
    str,
    TenantMapping | None,
    ScopePath | None,
    EffectiveScopedConfig | None,
    BudgetContext,
    list[str],
]:
    warnings: list[str] = []
    asserted_scope = principal.asserted_scope
    if asserted_scope is not None and requested_scope is not None and requested_scope != asserted_scope.leaf:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Requested runtime scope does not match authenticated scope.",
        )
    authoritative_scope = asserted_scope.leaf if asserted_scope is not None else requested_scope
    mapping: TenantMapping | None = None
    try:
        mapping_provider = plugin_registry.get_tenant_mapping_provider(
            config_settings.AGENTFLOW_TENANT_MAPPING_PROVIDER
        )
        mapping = await mapping_provider.resolve_tenant_mapping(principal=principal, scope=authoritative_scope)
    except PluginProviderNotFoundError as exc:
        warnings.append("tenant_mapping_provider_not_configured")
        logger.warning(str(exc))
    except PluginProviderUnavailableError as exc:
        logger.error(f"Runtime tenant mapping provider is unavailable: {exc}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Runtime tenant mapping is temporarily unavailable.",
        ) from exc
    except Exception as exc:  # noqa: BLE001 - auth succeeded; tenant fallback remains useful when available
        warnings.append("tenant_mapping_failed")
        logger.warning(f"Runtime tenant mapping failed, falling back when possible: {exc}", exc_info=True)

    tenant_name = (mapping.tenant_name if mapping is not None else principal.tenant_name) or ""
    if not tenant_name.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Runtime authentication succeeded but no AgentFlow tenant mapping was found.",
        )
    try:
        tenant_name = validate_tenant_name(tenant_name)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Runtime authentication resolved an invalid AgentFlow tenant.",
        ) from exc

    scope_for_resolution = authoritative_scope or (mapping.scope if mapping is not None else None)
    scope_path: ScopePath | None = None
    if scope_for_resolution is not None:
        try:
            resolver = plugin_registry.get_scope_resolver(config_settings.AGENTFLOW_SCOPE_RESOLVER_PROVIDER)
            candidate_scope_path = asserted_scope or await resolver.resolve_scope_path(
                principal=principal,
                scope=scope_for_resolution,
            )
            if candidate_scope_path is not None and isinstance(resolver, ValidatedScopePathResolver):
                candidate_scope_path = await resolver.resolve_validated_scope_path(
                    principal=principal,
                    path=tuple(segment.ref for segment in candidate_scope_path.segments),
                )
            if candidate_scope_path is None:
                warnings.append("scope_resolution_unavailable")
            else:
                scope_path = candidate_scope_path
        except PluginProviderNotFoundError as exc:
            warnings.append("scope_resolver_not_configured")
            logger.warning(str(exc))
        except PluginProviderUnavailableError as exc:
            logger.error(f"Runtime scope resolver is unavailable: {exc}", exc_info=True)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Runtime scope resolution is temporarily unavailable.",
            ) from exc
        except ValueError as exc:
            logger.warning(f"Runtime scope validation failed: {exc}")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Runtime scope path is invalid.",
            ) from exc
        except Exception as exc:  # noqa: BLE001 - scoped requests still fail closed below
            warnings.append("scope_resolution_failed")
            logger.warning(f"Runtime scope resolution failed: {exc}", exc_info=True)

    if authoritative_scope is not None and scope_path is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Runtime scoped identity could not be resolved.",
        )

    effective_config: EffectiveScopedConfig | None = None
    async with tenant_context(tenant_name):
        if scope_path is not None:
            try:
                effective_config = await effective_service.get_effective_config(
                    provider=scope_path.segments[0].ref.provider,
                    path=tuple(segment.ref for segment in scope_path.segments),
                )
                legacy_bindings = tuple(
                    EffectiveResourceBinding(
                        resource_type="knowledge_base",
                        resource_id=resource_id,
                        binding_document={},
                        source_type="inherited",
                        provider=scope_path.segments[0].ref.provider,
                        scope_type=scope_path.segments[0].ref.scope_type,
                        scope_id=scope_path.segments[0].ref.scope_id,
                        binding_id=None,
                    )
                    for resource_id in await knowledge_base_catalog_loader()
                )
                effective_config = replace(
                    effective_config,
                    effective_resource_bindings=effective_config.effective_resource_bindings + legacy_bindings,
                )
            except Exception as exc:  # noqa: BLE001 - scoped authorization cannot fall back to tenant defaults
                logger.error(f"Runtime effective config resolution failed: {exc}", exc_info=True)
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Runtime scoped policy could not be resolved.",
                ) from exc

        try:
            budget_context = await resolve_budget_context(
                principal=principal,
                tenant_name=tenant_name,
                scope_path=scope_path,
            )
        except Exception as exc:  # noqa: BLE001 - extension failures are an admission-boundary outage
            logger.error(f"Runtime budget context resolution failed: {exc}", exc_info=True)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Runtime budget context could not be resolved.",
            ) from exc

    return tenant_name, mapping, scope_path, effective_config, budget_context, warnings


def _scoped_context(
    *,
    principal: AuthPrincipal,
    tenant_name: str,
    mapping: TenantMapping | None,
    scope_path: ScopePath | None,
    effective_config: EffectiveScopedConfig | None,
    budget_context: BudgetContext,
    warnings: list[str],
) -> dict[str, Any]:
    effective_payload = _effective_config_payload(effective_config)
    fallback_reason = warnings[0] if warnings and scope_path is None else None
    account_id = _account_id(principal, scope_path)
    return jsonable_encoder(
        {
            "provider": principal.provider,
            "tenant": tenant_name,
            "accountId": account_id,
            "principal": _principal_payload(principal),
            "tenantMapping": _tenant_mapping_payload(mapping),
            "scopePath": _scope_path_payload(scope_path),
            "effectiveConfig": (effective_payload or {}).get("config", {}),
            "effectiveConfigDetail": effective_payload,
            "budgetContext": _budget_context_payload(budget_context),
            # Session-atomic activation: every replica follows the value captured
            # here, not its own potentially mixed environment setting.
            "scopePartitionEnforced": config_settings.RUNTIME_SCOPE_PARTITIONING_ENABLED,
            "fallback": {
                "tenantLevel": scope_path is None,
                "reason": fallback_reason,
            },
            "warnings": list(warnings),
            "metadata": _runtime_principal_metadata(principal),
        }
    )


def _browser_scoped_context(scoped_context: dict[str, Any]) -> dict[str, Any]:
    """Expose runtime settings while keeping financial authority server-side."""

    allowed = {
        "provider",
        "tenant",
        "accountId",
        "scopePath",
        "effectiveConfig",
        "effectiveConfigDetail",
        "fallback",
        "warnings",
        # principal, metadata, tenantMapping and budgetContext stay server-side:
        # no browser client reads them, and the session already carries them.
        # Snapshot references identify the session; they carry no authority.
        "policySnapshotId",
        "policySnapshotRevision",
        "policySnapshotDigest",
        "canonicalPartitionKey",
    }
    return {key: value for key, value in scoped_context.items() if key in allowed}


async def _persist_runtime_snapshot(
    *,
    tenant_name: str,
    principal_ref: PrincipalRef,
    principal_type: str,
    provider: str,
    session_family: uuid.UUID,
    snapshot_document: dict[str, Any],
    scoped_context: dict[str, Any],
    budget_context: BudgetContext,
    expires_at: int,
):
    """Write one row fencing the session by generation and by scoped policy.

    Also registers the budget reference data this session will reference. It
    belongs here rather than on the admission path: it is the same for every
    request in the session, and admission is latency-budgeted. Admission keeps
    its own idempotent registration as a safety net, so correctness does not
    depend on this having run.
    """

    from framework.budget.enforcement import warm_reference_data_in_session
    from framework.database.connection import get_database, tenant_context
    from framework.execution.runtime_sessions import (
        issue_runtime_snapshot_in_session,
        runtime_principal_key,
    )
    from framework.services.runtime_scope_policy_snapshot_service import (
        canonical_scope_partition,
        policy_digest,
        resource_keys_for_payload,
    )

    principal_key = runtime_principal_key(
        provider=principal_ref.provider,
        issuer=principal_ref.issuer,
        subject=principal_ref.subject,
    )
    raw_scope_path = scoped_context.get("scopePath")
    scope_path: list[Any] = raw_scope_path if isinstance(raw_scope_path, list) else []
    async with tenant_context(tenant_name):
        database = await get_database()
        async with database.async_session_factory() as session, session.begin():
            await warm_reference_data_in_session(session, budget_context)
            return await issue_runtime_snapshot_in_session(
                session,
                principal_key=principal_key,
                session_family=session_family,
                context_document=snapshot_document,
                expires_at=datetime.fromtimestamp(expires_at, tz=timezone.utc),
                tenant_name=tenant_name,
                principal_id=principal_ref.user_id,
                principal_type=principal_type,
                provider=provider,
                canonical_partition_key=canonical_scope_partition(tenant_name, scope_path),
                policy_revision=uuid.uuid4(),
                policy_digest=policy_digest(scoped_context),
                scope_path=scope_path,
                resource_keys=resource_keys_for_payload(scoped_context),
            )


async def _issue_runtime_session(
    *,
    principal: AuthPrincipal,
    tenant_name: str,
    scoped_context: dict[str, Any],
    budget_context: BudgetContext,
    session_family: uuid.UUID | None = None,
) -> RuntimeAuthExchangeResponse:
    now = int(time.time())
    expires_at = now + _runtime_session_ttl_seconds()
    scopes = _session_scopes(principal)
    scope_text = _scope_string(scopes)
    account_id = scoped_context.get("accountId") if isinstance(scoped_context, dict) else None
    principal_type = _session_principal_type(principal)
    principal_ref = PrincipalRef(
        provider=principal.provider,
        issuer=principal.issuer,
        subject=principal.subject,
        kind="service" if principal_type == "machine" else "human",
    )
    name = _principal_profile(principal)
    session_family = session_family or uuid.uuid4()
    snapshot_document = {
        "runtime": scoped_context,
        "email": principal.email,
        "name": name,
    }
    try:
        snapshot = await _persist_runtime_snapshot(
            tenant_name=tenant_name,
            principal_ref=principal_ref,
            principal_type=principal_type,
            provider=principal.provider,
            session_family=session_family,
            snapshot_document=snapshot_document,
            scoped_context=scoped_context,
            budget_context=budget_context,
            expires_at=expires_at,
        )
    except Exception as exc:  # noqa: BLE001 - no token may outlive a failed generation write
        logger.error(f"Runtime session snapshot persistence failed: {exc}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Runtime session issuance is temporarily unavailable.",
        ) from exc
    claims = {
        "iss": _runtime_session_issuers()[0],
        "aud": _runtime_session_audiences()[0],
        "iat": now,
        "exp": expires_at,
        "sub": principal.subject,
        "user_id": principal_ref.user_id,
        "principal_provider": principal_ref.provider,
        "principal_issuer": principal_ref.issuer,
        "principal_subject": principal_ref.subject,
        "tenant": tenant_name,
        "principal_type": principal_type,
        "token_use": RUNTIME_SESSION_TOKEN_USE,
        "scope": scope_text,
        "permissions": list(scopes),
        # The token stays opaque. Account, scope path, partition key and policy
        # digests live in the persisted snapshot, so nothing authoritative can
        # be read or tampered with from the token itself.
        "jti": uuid.uuid4().hex,
        "snapshot_id": str(snapshot.snapshot_id),
        "session_family": str(snapshot.session_family),
        "generation": snapshot.generation,
        "context_digest": snapshot.context_digest,
    }
    access_token = jwt.encode(
        jsonable_encoder(claims),
        _runtime_session_secret(),
        algorithm="HS256",
    )
    public_scoped_context = dict(scoped_context)
    public_scoped_context.update(
        {
            "policySnapshotId": str(snapshot.snapshot_id),
            "policySnapshotRevision": str(snapshot.policy_revision),
            "policySnapshotDigest": snapshot.policy_digest,
            "canonicalPartitionKey": snapshot.canonical_partition_key,
        }
    )
    return RuntimeAuthExchangeResponse(
        accessToken=access_token,
        expiresAt=expires_at,
        scope=scope_text,
        tenant=tenant_name,
        accountId=str(account_id) if account_id else None,
        capabilities=_capabilities(scopes),
        scopedContext=_browser_scoped_context(public_scoped_context),
        sessionFamily=snapshot.session_family,
    )


def _refresh_principal(
    current_principal: AuthenticatedPrincipal,
) -> tuple[AuthPrincipal, dict[str, Any], BudgetContext, uuid.UUID]:
    """Recover refresh authority from a verified, live runtime snapshot."""

    if current_principal.token_use != RUNTIME_SESSION_TOKEN_USE:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="A live runtime session is required.",
        )
    scoped_context = runtime_scoped_context_from_principal(current_principal)
    raw_principal = scoped_context.get("principal")
    if not isinstance(raw_principal, dict):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Runtime session identity is unavailable.",
        )
    raw_metadata = raw_principal.get("metadata")
    metadata = raw_metadata if isinstance(raw_metadata, dict) else {}
    raw_scopes = raw_principal.get("scopes")
    if not isinstance(raw_scopes, list) or not all(isinstance(scope, str) for scope in raw_scopes):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Runtime session identity is invalid.",
        )
    try:
        principal = AuthPrincipal.model_validate(
            {
                "provider": raw_principal.get("provider"),
                "issuer": raw_principal.get("issuer"),
                "subject": raw_principal.get("subject"),
                "principal_type": raw_principal.get("principalType"),
                "tenant_name": raw_principal.get("tenantName"),
                "tenant_id": raw_principal.get("tenantId"),
                "user_id": raw_principal.get("userId"),
                "email": raw_principal.get("email"),
                "display_name": raw_principal.get("displayName"),
                "scopes": tuple(raw_scopes),
                "metadata": metadata,
                "public_metadata_keys": tuple(metadata),
            }
        )
        session_family = uuid.UUID(str(current_principal.token_claims["session_family"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Runtime session identity is invalid.",
        ) from exc
    budget_context = current_principal.runtime_budget_context
    if budget_context is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Runtime session budget authority is unavailable.",
        )
    return principal, scoped_context, budget_context, session_family


@router.post("/auth/runtime/exchange", response_model=RuntimeAuthExchangeResponse)
async def exchange_runtime_auth(
    request: Request,
    body: RuntimeAuthExchangeRequest = Body(default_factory=RuntimeAuthExchangeRequest),
    effective_service: ScopedConfigEffectiveService = Depends(get_scoped_config_effective_service),
    knowledge_base_catalog_loader: RuntimeKnowledgeBaseCatalogLoader = Depends(
        get_runtime_knowledge_base_catalog_loader
    ),
) -> RuntimeAuthExchangeResponse:
    """Exchange a plugin-authenticated runtime assertion for an AgentFlow session."""
    metadata = _metadata_from_body(body)
    principal = await _authenticate_runtime_principal(request=request, body=body, metadata=metadata)
    requested_scope = body.scope.to_scope_ref(default_provider=principal.provider) if body.scope is not None else None
    tenant_name, mapping, scope_path, effective_config, budget_context, warnings = await _resolve_runtime_context(
        principal=principal,
        requested_scope=requested_scope,
        effective_service=effective_service,
        knowledge_base_catalog_loader=knowledge_base_catalog_loader,
    )
    scoped_context = _scoped_context(
        principal=principal,
        tenant_name=tenant_name,
        mapping=mapping,
        scope_path=scope_path,
        effective_config=effective_config,
        budget_context=budget_context,
        warnings=warnings,
    )
    return await _issue_runtime_session(
        principal=principal,
        tenant_name=tenant_name,
        scoped_context=scoped_context,
        budget_context=budget_context,
        session_family=body.sessionFamily,
    )


@router.post("/auth/runtime/refresh", response_model=RuntimeAuthExchangeResponse)
async def refresh_runtime_auth(
    current_principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> RuntimeAuthExchangeResponse:
    """Rotate a live AgentFlow runtime session without reusing its external assertion."""

    principal, scoped_context, budget_context, session_family = _refresh_principal(current_principal)
    return await _issue_runtime_session(
        principal=principal,
        tenant_name=current_principal.tenant_name,
        scoped_context=scoped_context,
        budget_context=budget_context,
        session_family=session_family,
    )
