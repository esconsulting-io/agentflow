"""Shared runtime context preparation and persisted session issuance."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import time
from typing import Any
import uuid

from fastapi.encoders import jsonable_encoder
import jwt
from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator, model_validator

from agentflow_core.budget import BudgetContext
from agentflow_core.budget.contributed_context import resolve_budget_context
from agentflow_core.config.settings import settings as config_settings
from agentflow_core.database.connection import get_database, tenant_context, validate_tenant_name
from agentflow_core.execution.runtime_scope_keys import policy_digest, resource_keys_for_payload
from agentflow_core.execution.runtime_session_tokens import (
    RUNTIME_SESSION_TOKEN_USE,
    RuntimeSessionError,
    runtime_session_audiences,
    runtime_session_issuers,
    runtime_session_secret,
)
from agentflow_core.execution.runtime_sessions import (
    RuntimeSessionSnapshot,
    issue_runtime_snapshot_in_session,
    runtime_principal_key,
)
from agentflow_core.execution.scoped_runtime import validate_runtime_effective_config
from agentflow_core.identity.display import ProfileObservation, extract_standard_profile_name, record_profiles
from agentflow_core.identity.plugin_adapter import plugin_principal_type, principal_kind_from_plugin_type
from agentflow_core.identity.scope_partition import canonical_scope_partition
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.contracts import (
    AuthPrincipal,
    PluginProviderUnavailableError,
    ScopePath,
    ScopeRef,
    TenantMapping,
    ValidatedScopePathResolver,
)
from agentflow_core.plugins.registry import PluginProviderNotFoundError, plugin_registry
from agentflow_core.scoping.scoped_config_effective_service import (
    EffectiveScopedConfig,
    ScopedConfigEffectiveService,
)
from agentflow_core.security.redaction import exception_log_data, exception_type_names
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.principal_ref import PrincipalRef
from agentflow_core.utils.validation import is_exact_str

logger = get_logger()
DEFAULT_RUNTIME_SESSION_SCOPES = ("agentflow:conversations", "agentflow:agent:chat")


class RuntimeSessionResult(BaseModel):
    """Issued session; expiresAt is the actual signed expiry in epoch seconds."""

    accessToken: str = Field(repr=False)
    expiresAt: int
    scope: str
    tenant: str
    accountId: str | None
    server_scoped_context: dict[str, Any] = Field(exclude=True, repr=False)
    sessionFamily: uuid.UUID

    @computed_field
    @property
    def scopedContext(self) -> JsonObject:
        """Client projection; full authority stays in server_scoped_context."""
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
        return {key: value for key, value in self.server_scoped_context.items() if key in allowed}


def _scope_string(scopes: tuple[str, ...]) -> str:
    return " ".join(scope for scope in scopes if scope)


def _session_scopes(principal: AuthPrincipal) -> tuple[str, ...]:
    if principal.principal_type in {"machine", "service"}:
        try:
            return _validate_grants(principal.scopes)
        except ValueError as exc:
            raise RuntimeSessionError(status_code=403, detail=str(exc)) from exc
    raw_scopes = config_settings.AGENTFLOW_RUNTIME_SESSION_SCOPES
    scopes = tuple(item for item in str(raw_scopes or "").split() if item)
    if not scopes:
        scopes = DEFAULT_RUNTIME_SESSION_SCOPES
    return tuple(dict.fromkeys(scopes))


def _runtime_session_ttl_seconds() -> int:
    ttl = config_settings.AGENTFLOW_RUNTIME_SESSION_TTL_SECONDS
    return min(3600, max(60, int(ttl)))


def _account_id(principal: AuthPrincipal, scope_path: ScopePath | None) -> str | None:
    if scope_path is not None:
        return scope_path.leaf.scope_id
    if principal.tenant_id:
        return principal.tenant_id
    return None


def _runtime_principal_metadata(principal: AuthPrincipal) -> dict[str, Any]:
    """Return the provider metadata the principal lists in ``runtime_metadata_keys``."""
    return {key: principal.metadata[key] for key in principal.runtime_metadata_keys if key in principal.metadata}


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


def runtime_effective_config_payload(effective_config: EffectiveScopedConfig | None) -> JsonObject | None:
    if effective_config is None:
        return None
    try:
        validated_config = validate_runtime_effective_config(effective_config.config)
    except ValueError as exc:
        raise RuntimeSessionError(
            status_code=500,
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


def _extension_failure(provider_id: str, exc: BaseException) -> dict[str, str]:
    """Log data for a tenant mapper or scope resolver failure: never the error's text, which can quote a credential.

    The principal these extensions receive comes from the runtime auth provider, which was handed the caller's token.
    Without ``exc_info`` and raised ``from None``, no traceback or exception chain shows that text either.
    """
    return {"provider": provider_id, "error_type": exception_type_names(exc)}


async def _resolve_scope_path(
    *,
    principal: AuthPrincipal,
    asserted_scope: ScopePath | None,
    scope: ScopeRef | None,
    warnings: list[str],
) -> ScopePath | None:
    """Resolve and validate the runtime scope path, adding a warning when the scope resolver cannot."""
    if scope is None:
        return None
    scope_path: ScopePath | None = None
    try:
        resolver = plugin_registry.get_scope_resolver(config_settings.AGENTFLOW_SCOPE_RESOLVER_PROVIDER)
        candidate_scope_path = asserted_scope or await resolver.resolve_scope_path(
            principal=principal,
            scope=scope,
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
        logger.warning(
            "Runtime scope resolver is not configured",
            event="runtime_session.scope_resolver.not_configured",
            data=_extension_failure(config_settings.AGENTFLOW_SCOPE_RESOLVER_PROVIDER, exc),
        )
    except PluginProviderUnavailableError as exc:
        logger.error(
            "Runtime scope resolver is unavailable",
            event="runtime_session.scope_resolver.unavailable",
            data=_extension_failure(config_settings.AGENTFLOW_SCOPE_RESOLVER_PROVIDER, exc),
            exc_info=False,  # error() would add the active traceback.
        )
        raise RuntimeSessionError(
            status_code=503,
            detail="Runtime scope resolution is temporarily unavailable.",
        ) from None
    except ValueError as exc:
        logger.warning(
            "Runtime scope validation failed",
            event="runtime_session.scope.validation_failed",
            data=_extension_failure(config_settings.AGENTFLOW_SCOPE_RESOLVER_PROVIDER, exc),
        )
        raise RuntimeSessionError(
            status_code=400,
            detail="Runtime scope path is invalid.",
        ) from None
    # allow[ERR-5/broad-catch-no-traceback:sensitive-message]: the error text can quote a credential
    except Exception as exc:  # noqa: BLE001 - scoped requests still fail closed below
        warnings.append("scope_resolution_failed")
        logger.warning(
            "Runtime scope resolution failed",
            event="runtime_session.scope.resolve_failed",
            data=_extension_failure(config_settings.AGENTFLOW_SCOPE_RESOLVER_PROVIDER, exc),
        )
    return scope_path


async def resolve_runtime_context(
    *,
    principal: AuthPrincipal,
    requested_scope: ScopeRef | None,
    effective_service: ScopedConfigEffectiveService,
    mapping_failure_is_fatal: bool = False,
    require_tenant_mapping: bool = False,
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
        raise RuntimeSessionError(
            status_code=403,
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
        if authoritative_scope is not None or mapping_failure_is_fatal:
            logger.error(
                "Runtime tenant mapping provider is unavailable",
                event="runtime_session.tenant_mapping.provider_missing",
                data=_extension_failure(config_settings.AGENTFLOW_TENANT_MAPPING_PROVIDER, exc),
                exc_info=False,  # error() would add the active traceback.
            )
            raise RuntimeSessionError(
                status_code=503,
                detail="Runtime tenant mapping is temporarily unavailable.",
            ) from None
        warnings.append("tenant_mapping_provider_not_configured")
        logger.warning(
            "Runtime tenant mapping provider is not configured",
            event="runtime_session.tenant_mapping.provider_not_configured",
            data=_extension_failure(config_settings.AGENTFLOW_TENANT_MAPPING_PROVIDER, exc),
        )
    except PluginProviderUnavailableError as exc:
        logger.error(
            "Runtime tenant mapping provider is unavailable",
            event="runtime_session.tenant_mapping.provider_unavailable",
            data=_extension_failure(config_settings.AGENTFLOW_TENANT_MAPPING_PROVIDER, exc),
            exc_info=False,  # error() would add the active traceback.
        )
        raise RuntimeSessionError(
            status_code=503,
            detail="Runtime tenant mapping is temporarily unavailable.",
        ) from None
    # allow[ERR-5/broad-catch-no-traceback:sensitive-message]: the error text can quote a credential
    except Exception as exc:  # noqa: BLE001 - auth succeeded; tenant fallback remains useful when available
        if authoritative_scope is not None or mapping_failure_is_fatal:
            logger.error(
                "Runtime tenant mapping failed without a safe fallback",
                event="runtime_session.tenant_mapping_failed",
                data=_extension_failure(config_settings.AGENTFLOW_TENANT_MAPPING_PROVIDER, exc),
                exc_info=False,  # error() would add the active traceback.
            )
            raise RuntimeSessionError(
                status_code=503,
                detail="Runtime tenant mapping is temporarily unavailable.",
            ) from None
        warnings.append("tenant_mapping_failed")
        logger.warning(
            "Runtime tenant mapping failed, falling back when possible",
            event="runtime_session.tenant_mapping.fallback",
            data=_extension_failure(config_settings.AGENTFLOW_TENANT_MAPPING_PROVIDER, exc),
        )

    if (require_tenant_mapping or authoritative_scope is not None) and mapping is None:
        raise RuntimeSessionError(
            status_code=401,
            detail="Runtime session tenant authority is unavailable.",
        )

    tenant_name = (mapping.tenant_name if mapping is not None else principal.tenant_name) or ""
    if not tenant_name.strip():
        raise RuntimeSessionError(
            status_code=400,
            detail="Runtime authentication succeeded but no AgentFlow tenant mapping was found.",
        )
    try:
        tenant_name = validate_tenant_name(tenant_name)
    except ValueError as exc:
        raise RuntimeSessionError(
            status_code=400,
            detail="Runtime authentication resolved an invalid AgentFlow tenant.",
        ) from exc

    scope_path = await _resolve_scope_path(
        principal=principal,
        asserted_scope=asserted_scope,
        scope=authoritative_scope or (mapping.scope if mapping is not None else None),
        warnings=warnings,
    )

    if authoritative_scope is not None and scope_path is None:
        raise RuntimeSessionError(
            status_code=503,
            detail="Runtime scoped identity could not be resolved.",
        )

    effective_config, budget_context = await prepare_runtime_context(
        principal=principal,
        tenant_name=tenant_name,
        scope_path=scope_path,
        effective_service=effective_service,
    )
    return tenant_name, mapping, scope_path, effective_config, budget_context, warnings


async def prepare_runtime_context(
    *,
    principal: AuthPrincipal,
    tenant_name: str,
    scope_path: ScopePath | None,
    effective_service: ScopedConfigEffectiveService,
) -> tuple[EffectiveScopedConfig | None, BudgetContext]:
    effective_config: EffectiveScopedConfig | None = None
    try:
        async with tenant_context(tenant_name):
            if scope_path is not None:
                try:
                    effective_config = await effective_service.get_effective_config(
                        provider=scope_path.segments[0].ref.provider,
                        path=tuple(segment.ref for segment in scope_path.segments),
                    )
                    if not isinstance(effective_config, EffectiveScopedConfig):
                        raise ValueError("Missing runtime effective configuration")
                    # Ownerless/unbound legacy KBs are quarantined from scoped
                    # runtime sessions. Visibility requires both an immutable owner
                    # on the selected path and an explicit effective binding.
                except Exception as exc:  # noqa: BLE001 - scoped authorization cannot fall back to tenant defaults
                    logger.error(
                        "Runtime effective config resolution failed",
                        exc_info=True,
                        event="runtime_session.effective_config.resolve_failed",
                        data=exception_log_data(exc),
                    )
                    raise RuntimeSessionError(
                        status_code=503,
                        detail="Runtime scoped policy could not be resolved.",
                    ) from exc

            try:
                budget_context = await resolve_budget_context(
                    principal=principal,
                    tenant_name=tenant_name,
                    scope_path=scope_path,
                )
                if not isinstance(budget_context, BudgetContext):
                    raise ValueError("Missing runtime budget context")
            # allow[ERR-5/broad-catch-no-traceback:sensitive-message]: the error text can quote a credential
            except Exception as exc:  # noqa: BLE001 - extension failures are an admission-boundary outage
                # The budget primary-context provider and guardrail-identity contributor both receive the principal.
                # Neither has a configured ID, so the event and the exception types are what can be logged.
                logger.error(
                    "Runtime budget context resolution failed",
                    event="runtime_session.budget_context.resolve_failed",
                    data={"error_type": exception_type_names(exc)},
                    exc_info=False,  # error() would add the active traceback.
                )
                raise RuntimeSessionError(
                    status_code=503,
                    detail="Runtime budget context could not be resolved.",
                ) from None
    except RuntimeSessionError:
        raise
    except Exception as exc:  # noqa: BLE001 - tenant acquisition is part of the resolution boundary
        raise RuntimeSessionError(
            status_code=503, detail="Runtime context resolution is temporarily unavailable."
        ) from exc

    return effective_config, budget_context


def build_runtime_scoped_context(
    *,
    principal: AuthPrincipal,
    tenant_name: str,
    mapping: TenantMapping | None,
    scope_path: ScopePath | None,
    effective_config: EffectiveScopedConfig | None,
    budget_context: BudgetContext,
    warnings: list[str],
) -> JsonObject:
    effective_payload = runtime_effective_config_payload(effective_config)
    fallback_reason = warnings[0] if warnings and scope_path is None else None
    account_id = _account_id(principal, scope_path)
    return jsonable_encoder(
        {
            # The resolver owns the path. The nested principal keeps the sign-in provider.
            "provider": scope_path.leaf.provider if scope_path is not None else principal.provider,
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


async def _persist_runtime_snapshot(
    *,
    tenant_name: str,
    principal_ref: PrincipalRef,
    principal_type: str,
    provider: str,
    session_family: uuid.UUID,
    snapshot_document: dict[str, Any],
    scoped_context: dict[str, Any],
    expires_at: int,
    profile_observed_at: datetime | None = None,
) -> RuntimeSessionSnapshot:
    """Write one row fencing the session by generation and by scoped policy."""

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
            profile_name = snapshot_document.get("name")
            if (
                profile_observed_at is not None
                and isinstance(profile_name, str)
                and 0 < len(profile_name.strip()) <= 512
            ):
                await record_profiles(
                    session,
                    [
                        ProfileObservation(
                            tenant_name=tenant_name,
                            principal_id=principal_ref.user_id,
                            scope_partition_key=canonical_scope_partition(tenant_name, scope_path),
                            display_name=profile_name.strip(),
                            source="verified_auth",
                            observed_at=profile_observed_at,
                        )
                    ],
                )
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


async def issue_runtime_session(
    *,
    principal: AuthPrincipal,
    tenant_name: str,
    scoped_context: JsonObject,
    session_family: uuid.UUID | None = None,
    lifetime_seconds: int | None = None,
    client_id: str | None = None,
    profile_observed_at: datetime | None = None,
) -> RuntimeSessionResult:
    now = int(time.time())
    ttl = lifetime_seconds if lifetime_seconds is not None else _runtime_session_ttl_seconds()
    if principal.principal_type in {"machine", "service"}:
        if (
            not config_settings.RUNTIME_SCOPE_PARTITIONING_ENABLED
            or scoped_context.get("scopePartitionEnforced") is not True
            or not scoped_context.get("scopePath")
        ):
            raise RuntimeSessionError(
                status_code=503, detail="Machine sessions require active scope partition enforcement."
            )
        ttl = min(ttl, 300)
    expires_at = now + ttl
    scopes = _session_scopes(principal)
    scope_text = _scope_string(scopes)
    account_id = scoped_context.get("accountId") if isinstance(scoped_context, dict) else None
    principal_kind = principal_kind_from_plugin_type(principal.principal_type)
    principal_type = plugin_principal_type(principal_kind)
    principal_ref = PrincipalRef(
        provider=principal.provider,
        issuer=principal.issuer,
        subject=principal.subject,
        kind=principal_kind,
    )
    name = _principal_profile(principal)
    session_family = session_family or uuid.uuid4()
    snapshot_document = {
        "runtime": scoped_context,
        "email": principal.email,
        "name": name,
        "clientId": client_id,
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
            expires_at=expires_at,
            profile_observed_at=profile_observed_at,
        )
    except Exception as exc:  # noqa: BLE001 - no token may outlive a failed generation write
        logger.error(
            "Runtime session snapshot persistence failed",
            exc_info=True,
            event="runtime_session.snapshot_persist_failed",
            data=exception_log_data(exc),
        )
        raise RuntimeSessionError(
            status_code=503,
            detail="Runtime session issuance is temporarily unavailable.",
        ) from exc
    claims = {
        "iss": runtime_session_issuers()[0],
        "aud": runtime_session_audiences()[0],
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
        runtime_session_secret(),
        algorithm="HS256",
    )
    server_scoped_context = dict(scoped_context)
    server_scoped_context.update(
        {
            "policySnapshotId": str(snapshot.snapshot_id),
            "policySnapshotRevision": str(snapshot.policy_revision),
            "policySnapshotDigest": snapshot.policy_digest,
            "canonicalPartitionKey": snapshot.canonical_partition_key,
        }
    )
    return RuntimeSessionResult(
        accessToken=access_token,
        expiresAt=expires_at,
        scope=scope_text,
        tenant=tenant_name,
        accountId=str(account_id) if account_id else None,
        server_scoped_context=server_scoped_context,
        sessionFamily=snapshot.session_family,
    )


def _validate_grants(grants: tuple[str, ...]) -> tuple[str, ...]:
    if not grants or any(not grant or any(char.isspace() for char in grant) for grant in grants):
        raise ValueError("Machine sessions require explicit nonempty capability grants without whitespace.")
    return tuple(dict.fromkeys(grants))


class MachineRuntimeSessionRequest(BaseModel):
    """Trusted in-process authority supplied after extension authentication/authorization.

    The extension verifies identity, tenant access, and the complete scope ancestry.
    No request headers, deployment defaults, or tenant mapping fallbacks are used.
    Identity provider is independent of the directory that owns scope_path.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    identity: PrincipalRef
    tenant_name: str
    scope_path: ScopePath
    grants: tuple[str, ...]
    lifetime_seconds: int = Field(gt=0)
    client_id: str | None = None

    @field_validator("tenant_name")
    @classmethod
    def _tenant(cls, value: str) -> str:
        if validate_tenant_name(value) != value:
            raise ValueError("tenant_name must be a canonical lowercase tenant without padding")
        return value

    @field_validator("grants")
    @classmethod
    def _grants(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _validate_grants(value)

    @field_validator("client_id")
    @classmethod
    def _client(cls, value: str | None) -> str | None:
        if value is not None and not is_exact_str(value):
            raise ValueError("client_id must be nonempty and unpadded")
        return value

    @model_validator(mode="after")
    def _authority(self) -> MachineRuntimeSessionRequest:
        if self.identity.kind != "service":
            raise ValueError("Machine sessions require a verified service identity")
        # Structural validation complements the extension's directory authorization.
        previous = None
        seen = set()
        for segment in self.scope_path.segments:
            ref = segment.ref
            key = (ref.provider, ref.scope_type, ref.scope_id)
            if key in seen or segment.parent_ref != previous or segment.disabled:
                raise ValueError("Machine sessions require a validated scope ancestry")
            if ref.provider != ref.provider.lower() or ref.scope_type != ref.scope_type.lower():
                raise ValueError("Scope provider and type must be canonical lowercase identifiers")
            if any(value != value.strip() for value in key):
                raise ValueError("Scope identifiers must not contain padding")
            seen.add(key)
            previous = ref
        return self


async def issue_machine_runtime_session(request: MachineRuntimeSessionRequest) -> RuntimeSessionResult:
    """Issue at most five minutes of scoped authority; storage failure yields no token."""
    if not config_settings.RUNTIME_SCOPE_PARTITIONING_ENABLED:
        raise RuntimeSessionError(
            status_code=503, detail="Machine sessions require active scope partition enforcement."
        )
    principal = AuthPrincipal(
        provider=request.identity.provider,
        issuer=request.identity.issuer,
        subject=request.identity.subject,
        principal_type="machine",
        user_id=request.identity.user_id,
        tenant_name=request.tenant_name,
        scopes=request.grants,
        asserted_scope=request.scope_path,
    )

    effective_config, budget_context = await prepare_runtime_context(
        principal=principal,
        tenant_name=request.tenant_name,
        scope_path=request.scope_path,
        effective_service=ScopedConfigEffectiveService(),
    )
    context = build_runtime_scoped_context(
        principal=principal,
        tenant_name=request.tenant_name,
        mapping=None,
        scope_path=request.scope_path,
        effective_config=effective_config,
        budget_context=budget_context,
        warnings=[],
    )
    return await issue_runtime_session(
        principal=principal,
        tenant_name=request.tenant_name,
        scoped_context=context,
        lifetime_seconds=min(request.lifetime_seconds, 300),
        client_id=request.client_id,
    )
