"""First-party integrations API — tenant-admin CRUD for external provider keys.

External tool providers (Perplexity, NewsAPI, X, Reddit, …) are configured here
as first-class *integrations*. Each integration groups one or more credential
fields; the runtime resolver still works in terms of the underlying *key id*.

Storage lives in the dedicated ``tenant_integrations`` table and is mediated by
:mod:`framework.services.tenant_external_api_key_service`. The platform
environment keys remain the fallback when a tenant has not configured an
integration field.

Every route requires a tenant-admin principal (same guard as the LLM-config
endpoints). Secret values are never echoed back; only non-secret descriptors
(``last_four``, configuration state) are returned.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any, Literal, cast

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel

from app.endpoints.principal_guards import require_tenant_admin_principal
from app.endpoints.request_context import set_request_tool_context
from app.endpoints.shared import SuccessResponse, get_agent_registry, invalidate_agent_runtime_cache
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal, security
from framework.integrations.availability import IntegrationAvailability, get_integration_availability
from framework.integrations.credential_resolver import get_credential_resolver
from framework.integrations.manifests import INTEGRATION_SPECS, IntegrationField, IntegrationManifest
from framework.integrations.native_provisioning import (
    NativeIntegrationState,
    get_native_integration_provisioning_service,
)
from framework.integrations.probes import run_integration_probe
from framework.logging.enhanced_logger import get_logger
from framework.registry import tool_registry
from framework.security.redaction import redact_text
from framework.services.tenant_external_api_key_service import (
    INTEGRATION_STATUS_CONFIGURED,
    INTEGRATION_STATUS_CONNECTED,
    INTEGRATION_STATUS_ERROR,
    INTEGRATION_STATUS_UNCONFIGURED,
    IntegrationStatus,
    get_tenant_external_api_key_service,
)

router = APIRouter(prefix="/integrations", tags=["integrations"])
logger = get_logger()

IntegrationSource = Literal["tenant", "platform", "default", "managed_secret", "shared", "none"]
_INTEGRATION_SOURCES: frozenset[str] = frozenset({"tenant", "platform", "default", "managed_secret", "shared", "none"})


def _field_is_secret(field: IntegrationField) -> bool:
    return field.secret


class IntegrationFieldSpecResponse(BaseModel):
    """Static descriptor for one credential field of an integration."""

    id: str
    label: str
    secret: bool
    required: bool
    placeholder: str | None = None
    help: str | None = None


class IntegrationFieldStatusResponse(BaseModel):
    """Per-field configuration state for the current tenant."""

    id: str
    configured: bool
    last_four: str | None = None
    source: str  # "tenant" | "platform" | "none"


class IntegrationToolBindingResponse(BaseModel):
    """Catalog-visible binding from an integration to a code-defined tool."""

    tool_name: str
    agent_name: str | None = None
    capability: str | None = None


class IntegrationAgentBindingResponse(BaseModel):
    """Catalog-visible binding from an integration to a code-defined agent surface."""

    agent_name: str
    binding_type: str
    parent_agent_name: str | None = None


class IntegrationAvailabilityResponse(BaseModel):
    """Non-secret provider availability for the current tenant."""

    configured: bool
    state: Literal["available", "not_configured", "error"]
    source: IntegrationSource
    message: str | None = None


class IntegrationProvisioningResponse(BaseModel):
    """Non-secret install/enablement state for native manifest bindings."""

    state: Literal["not_installed", "enabled", "disabled", "partial"]
    installed: bool
    enabled: bool
    disabled: bool
    enabled_tool_names: list[str]
    disabled_tool_names: list[str]
    missing_tool_names: list[str]
    enabled_agent_names: list[str]
    disabled_agent_names: list[str]
    missing_agent_names: list[str]


class IntegrationResponse(BaseModel):
    """Full integration view: spec + per-tenant configuration status."""

    id: str
    display_name: str
    category: str
    description: str
    auth_scheme: str
    credential_mode: str
    docs_url: str | None = None
    auth_scheme: str
    credential_mode: str
    capabilities: list[str]
    fields: list[IntegrationFieldSpecResponse]
    tool_bindings: list[IntegrationToolBindingResponse]
    agent_bindings: list[IntegrationAgentBindingResponse]
    availability: IntegrationAvailabilityResponse
    provisioning: IntegrationProvisioningResponse | None = None
    configured: bool
    source: str  # "tenant" | "platform" | "managed_secret" | "none"
    field_status: list[IntegrationFieldStatusResponse]
    status: str
    last_tested_at: datetime | None = None
    last_test_error: str | None = None


class IntegrationListResponse(BaseModel):
    integrations: list[IntegrationResponse]


class IntegrationTestResponse(BaseModel):
    ok: bool
    error: str | None = None


class IntegrationInstallResponse(BaseModel):
    integration: IntegrationResponse
    message: str
    provisioned_tool_names: list[str]
    provisioned_agent_names: list[str]


def _validate_save_integration_payload(payload: Any) -> dict[str, str]:
    """Validate the secret-bearing save body without echoing rejected values."""
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object.")

    extra_fields = sorted(set(payload) - {"credentials"})
    if extra_fields:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported request field(s): {', '.join(extra_fields)}",
        )

    if "credentials" not in payload:
        raise HTTPException(status_code=400, detail="Request body requires credentials.")

    raw_credentials = payload["credentials"]
    if not isinstance(raw_credentials, dict):
        raise HTTPException(
            status_code=400,
            detail="credentials must be an object mapping field ids to string values.",
        )

    credentials: dict[str, str] = {}
    for field_id, raw_value in raw_credentials.items():
        if not isinstance(field_id, str) or not field_id:
            raise HTTPException(status_code=400, detail="Credential field ids must be non-empty strings.")
        if not isinstance(raw_value, str):
            raise HTTPException(
                status_code=400,
                detail=f"Credential field {field_id!r} must be a string.",
            )
        credentials[field_id] = raw_value
    return credentials


def _field_source(field_status) -> str:
    if field_status.tenant_configured:
        return "tenant"
    if field_status.platform_configured:
        return "platform"
    return "none"


def _integration_source(
    status: IntegrationStatus,
    *,
    native_state: NativeIntegrationState | None = None,
) -> IntegrationSource:
    """Roll per-field sources into one integration-level source.

    ``tenant`` when any field is tenant-configured, else ``platform`` when every
    field has a platform fallback or an explicit non-secret default. Native
    providers use their managed credential availability source.
    """
    if native_state is not None:
        return native_state.availability.source
    if any(field.tenant_configured for field in status.fields):
        return "tenant"
    spec = INTEGRATION_SPECS[status.integration_id]
    if spec.credential_mode == "managed_key_pair":
        return "none"
    fields_by_id = {field.field_id: field for field in spec.fields}
    if status.fields and all(
        field.platform_configured
        or (fields_by_id.get(field.field_id) is not None and fields_by_id[field.field_id].default is not None)
        for field in status.fields
    ):
        return "platform"
    return "none"


def _integration_configured(status: IntegrationStatus) -> bool:
    """True when every field resolves (tenant override, platform fallback, or spec default)."""
    if not status.fields:
        return False
    spec = INTEGRATION_SPECS[status.integration_id]
    fields_by_id = {field.field_id: field for field in spec.fields}
    return all(
        field.tenant_configured
        or field.platform_configured
        or (fields_by_id.get(field.field_id) is not None and fields_by_id[field.field_id].default is not None)
        for field in status.fields
    )


def _coerce_integration_source(source: str) -> IntegrationSource:
    if source in _INTEGRATION_SOURCES:
        return cast(IntegrationSource, source)
    return "none"


def _integration_availability_state(
    status: str, *, configured: bool
) -> Literal["available", "not_configured", "error"]:
    if configured:
        return "available"
    if status == INTEGRATION_STATUS_ERROR:
        return "error"
    return "not_configured"


def _availability_response(
    *,
    configured: bool,
    source: IntegrationSource,
    message: str | None = None,
) -> IntegrationAvailabilityResponse:
    return IntegrationAvailabilityResponse(
        configured=configured,
        state="available" if configured else "not_configured",
        source=source,
        message=message,
    )


def _runtime_availability_response(availability: IntegrationAvailability) -> IntegrationAvailabilityResponse:
    return IntegrationAvailabilityResponse(
        configured=availability.configured,
        state=_integration_availability_state(availability.status, configured=availability.configured),
        source=_coerce_integration_source(availability.source),
        message=availability.reason,
    )


def _native_provisioning_response(native_state: NativeIntegrationState) -> IntegrationProvisioningResponse:
    provisioning = native_state.provisioning
    return IntegrationProvisioningResponse(
        state=provisioning.state,
        installed=provisioning.installed,
        enabled=provisioning.enabled,
        disabled=provisioning.disabled,
        enabled_tool_names=list(provisioning.enabled_tool_names),
        disabled_tool_names=list(provisioning.disabled_tool_names),
        missing_tool_names=list(provisioning.missing_tool_names),
        enabled_agent_names=list(provisioning.enabled_agent_names),
        disabled_agent_names=list(provisioning.disabled_agent_names),
        missing_agent_names=list(provisioning.missing_agent_names),
    )


def _integration_response(
    status: IntegrationStatus,
    *,
    native_state: NativeIntegrationState | None = None,
    runtime_availability: IntegrationAvailability | None = None,
) -> IntegrationResponse:
    spec = INTEGRATION_SPECS[status.integration_id]
    field_specs = [
        IntegrationFieldSpecResponse(
            id=field.field_id,
            label=field.display_name,
            secret=_field_is_secret(field),
            required=field.required,
            placeholder=field.placeholder,
            help=field.description or None,
        )
        for field in spec.fields
    ]
    field_status = [
        IntegrationFieldStatusResponse(
            id=field.field_id,
            configured=field.tenant_configured,
            last_four=field.last_four,
            source=_field_source(field),
        )
        for field in status.fields
    ]
    configured = _integration_configured(status)
    source = _integration_source(status, native_state=native_state)
    availability = _availability_response(configured=configured, source=source)
    provisioning = None
    integration_status = status.status
    if native_state is not None:
        configured = native_state.availability.configured
        availability = IntegrationAvailabilityResponse(
            configured=configured,
            state=native_state.availability.state,
            source=source,
            message=native_state.availability.message,
        )
        provisioning = _native_provisioning_response(native_state)
        integration_status = INTEGRATION_STATUS_CONFIGURED if configured else INTEGRATION_STATUS_UNCONFIGURED
    elif runtime_availability is not None:
        configured = runtime_availability.configured
        source = _coerce_integration_source(runtime_availability.source)
        availability = _runtime_availability_response(runtime_availability)
        integration_status = INTEGRATION_STATUS_CONFIGURED if configured else INTEGRATION_STATUS_UNCONFIGURED
    return IntegrationResponse(
        id=status.integration_id,
        display_name=status.display_name,
        category=status.category,
        description=status.description,
        auth_scheme=spec.auth_scheme,
        credential_mode=spec.credential_mode,
        docs_url=spec.docs_url,
        capabilities=list(spec.capabilities),
        fields=field_specs,
        tool_bindings=[
            IntegrationToolBindingResponse(**binding_payload) for binding_payload in spec.tool_bindings_to_dicts()
        ],
        agent_bindings=[
            IntegrationAgentBindingResponse(**binding_payload) for binding_payload in spec.agent_bindings_to_dicts()
        ],
        availability=availability,
        provisioning=provisioning,
        configured=configured,
        source=source,
        field_status=field_status,
        status=integration_status,
        last_tested_at=status.last_tested_at,
        last_test_error=status.last_test_error,
    )


def _require_known_integration(integration_id: str) -> IntegrationManifest:
    spec = INTEGRATION_SPECS.get(integration_id)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"Unknown integration id {integration_id!r}.")
    return spec


def _require_external_api_key_integration(integration_id: str) -> IntegrationManifest:
    spec = _require_known_integration(integration_id)
    if not spec.uses_external_api_keys:
        raise HTTPException(
            status_code=400,
            detail=f"Integration {integration_id!r} does not support credential updates through this endpoint.",
        )
    return spec


async def _integration_status_or_404(tenant_id: str, integration_id: str) -> IntegrationStatus:
    _require_known_integration(integration_id)
    statuses = await get_tenant_external_api_key_service().list_integration_status(tenant_id)
    for status in statuses:
        if status.integration_id == integration_id:
            return status
    # ``list_integration_status`` always returns a row per spec; a miss here
    # means the spec drifted from the service and must surface, not 404.
    raise HTTPException(status_code=500, detail=f"Integration {integration_id!r} status could not be resolved.")


async def _native_states_for_statuses(
    statuses: list[IntegrationStatus],
    tenant_id: str,
) -> dict[str, NativeIntegrationState]:
    native_ids = [
        status.integration_id
        for status in statuses
        if _uses_native_provisioning(INTEGRATION_SPECS[status.integration_id])
    ]
    if not native_ids:
        return {}
    resolved = await asyncio.gather(
        *(_safe_native_state(integration_id, tenant_id) for integration_id in native_ids),
    )
    return {
        integration_id: state for integration_id, state in zip(native_ids, resolved, strict=True) if state is not None
    }


async def _safe_native_state(provider_id: str, tenant_id: str) -> NativeIntegrationState | None:
    try:
        return await get_native_integration_provisioning_service().get_state(provider_id, tenant_id)
    except Exception as exc:  # noqa: BLE001 - list/detail status is best-effort and non-secret
        logger.warning(
            f"Native integration state lookup failed for {provider_id}/{tenant_id}: "
            f"{redact_text(str(exc), max_chars=500)}",
            event="native_integration.state_lookup_failed",
            data={"provider_id": provider_id, "error_type": type(exc).__name__},
        )
        return None


def _uses_native_provisioning(spec: IntegrationManifest) -> bool:
    return spec.credential_mode == "managed_key_pair"


def _uses_managed_oauth_installation(spec: IntegrationManifest) -> bool:
    return spec.credential_mode == "managed_oauth_installation"


async def _managed_oauth_availabilities_for_statuses(
    statuses: list[IntegrationStatus],
    tenant_id: str,
) -> dict[str, IntegrationAvailability]:
    integration_ids = [
        status.integration_id
        for status in statuses
        if _uses_managed_oauth_installation(INTEGRATION_SPECS[status.integration_id])
    ]
    if not integration_ids:
        return {}
    resolved = await asyncio.gather(
        *(get_integration_availability(integration_id, tenant_id=tenant_id) for integration_id in integration_ids),
    )
    return dict(zip(integration_ids, resolved, strict=True))


async def _test_managed_oauth_integration(
    spec: IntegrationManifest,
    tenant_id: str,
) -> IntegrationTestResponse:
    if spec.provider_id != "slack_agent":
        raise HTTPException(
            status_code=400,
            detail=f"Managed OAuth integration {spec.provider_id!r} does not support connection tests.",
        )

    from framework.services.slack_integration_service import get_slack_integration_service

    availability = await get_integration_availability(spec.provider_id, tenant_id=tenant_id)
    if not availability.configured:
        return IntegrationTestResponse(ok=False, error=availability.reason)

    service = get_slack_integration_service()
    installations = await service.list_installations(tenant_id=tenant_id, include_disabled=False)
    if not installations:
        return IntegrationTestResponse(ok=False, error="No enabled Slack workspace installation is available.")

    try:
        result = await service.test_installation_connection(
            tenant_id=tenant_id,
            slack_team_id=str(installations[0].slack_team_id),
        )
    except Exception as exc:  # noqa: BLE001 - connection tests return sanitized status instead of raw 500s
        error = redact_text(str(exc), max_chars=500) or "Slack connection test failed."
        logger.warning(
            f"Slack managed OAuth integration test failed for {tenant_id}: {error}",
            event="integration.test.slack_failed",
            data={"integration_id": spec.provider_id, "error_type": type(exc).__name__},
        )
        return IntegrationTestResponse(ok=False, error=error)
    return IntegrationTestResponse(ok=result.ok, error=result.error)


async def _invalidate_native_integration_caches(operation: str) -> None:
    try:
        tool_registry.invalidate_tenant_state()
        await invalidate_agent_runtime_cache(operation, registry_factory=get_agent_registry)
    except Exception as exc:
        logger.error(
            f"Native integration mutation committed but cache invalidation failed after {operation}: "
            f"{redact_text(str(exc), max_chars=500)}",
            event="native_integration.cache_invalidation_failed",
            data={"operation": operation},
            exc_info=True,
        )
        raise HTTPException(
            status_code=500,
            detail="Integration mutation committed but cache invalidation failed",
        ) from exc


async def _invalidate_native_integration_caches_best_effort(operation: str) -> None:
    try:
        await _invalidate_native_integration_caches(operation)
    except HTTPException:
        return


@router.get("", response_model=IntegrationListResponse)
async def list_integrations(
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> IntegrationListResponse:
    """List every integration with its per-tenant configuration status."""
    await require_tenant_admin_principal(current_user, detail="This endpoint requires a tenant admin principal.")
    await set_request_tool_context(current_user=current_user, credentials=credentials)
    statuses = await get_tenant_external_api_key_service().list_integration_status(current_user.tenant_name)
    native_states = await _native_states_for_statuses(statuses, current_user.tenant_name)
    managed_oauth_availabilities = await _managed_oauth_availabilities_for_statuses(statuses, current_user.tenant_name)
    return IntegrationListResponse(
        integrations=[
            _integration_response(
                status,
                native_state=native_states.get(status.integration_id),
                runtime_availability=managed_oauth_availabilities.get(status.integration_id),
            )
            for status in statuses
        ]
    )


@router.get("/{integration_id}", response_model=IntegrationResponse)
async def get_integration(
    integration_id: str = Path(..., min_length=1, max_length=64),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> IntegrationResponse:
    """Return a single integration with its per-tenant configuration status."""
    await require_tenant_admin_principal(current_user, detail="This endpoint requires a tenant admin principal.")
    await set_request_tool_context(current_user=current_user, credentials=credentials)
    status = await _integration_status_or_404(current_user.tenant_name, integration_id)
    native_state = None
    runtime_availability = None
    spec = INTEGRATION_SPECS[integration_id]
    if _uses_native_provisioning(spec):
        native_state = await _safe_native_state(integration_id, current_user.tenant_name)
    elif _uses_managed_oauth_installation(spec):
        runtime_availability = await get_integration_availability(integration_id, tenant_id=current_user.tenant_name)
    return _integration_response(status, native_state=native_state, runtime_availability=runtime_availability)


@router.put("/{integration_id}", response_model=IntegrationResponse)
async def save_integration(
    request: Request,
    integration_id: str = Path(..., min_length=1, max_length=64),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> IntegrationResponse:
    """Replace an integration's credentials (full set of required fields)."""
    await require_tenant_admin_principal(current_user, detail="This endpoint requires a tenant admin principal.")
    spec = _require_external_api_key_integration(integration_id)
    try:
        payload = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Request body must be valid JSON.") from exc
    credentials = _validate_save_integration_payload(payload)

    valid_field_ids = {field.field_id for field in spec.fields}
    unknown = sorted(set(credentials) - valid_field_ids)
    if unknown:
        allowed = ", ".join(sorted(valid_field_ids))
        raise HTTPException(
            status_code=400,
            detail=f"Integration {integration_id!r} has no field(s) {unknown}. Allowed fields: {allowed}",
        )

    # Required fields must be present and non-empty. Optional fields (e.g. reddit
    # user_agent) may be omitted entirely — the tool supplies a runtime default —
    # but any field that *is* supplied must still be non-empty (rejected below by
    # the service / save layer when blank). Collect both classes of problem.
    missing: list[str] = []
    blank: list[str] = []
    for field in spec.fields:
        value = credentials.get(field.field_id)
        present = isinstance(value, str) and bool(value.strip())
        if field.required and not present:
            missing.append(field.field_id)
        elif field.field_id in credentials and not present:
            blank.append(field.field_id)
    if missing:
        raise HTTPException(
            status_code=400,
            detail=f"Integration {integration_id!r} requires non-empty value(s) for: {', '.join(sorted(missing))}",
        )
    if blank:
        raise HTTPException(
            status_code=400,
            detail=f"Integration {integration_id!r} received empty value(s) for: {', '.join(sorted(blank))}",
        )

    try:
        await get_tenant_external_api_key_service().save_integration_credentials(
            tenant_id=current_user.tenant_name,
            integration_id=integration_id,
            credentials=credentials,
            user_id=current_user.user_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=redact_text(str(exc))) from exc

    await invalidate_agent_runtime_cache(
        "integration credential save",
        registry_factory=get_agent_registry,
        raise_on_failure=False,
    )
    status = await _integration_status_or_404(current_user.tenant_name, integration_id)
    return _integration_response(status)


@router.post("/{integration_id}/test", response_model=IntegrationTestResponse)
async def test_integration(
    integration_id: str = Path(..., min_length=1, max_length=64),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> IntegrationTestResponse:
    """Run a real live-connection probe against the integration's provider.

    Each field's underlying key id is resolved (tenant override or platform
    fallback) into a plaintext credential set, then a per-provider probe issues
    the cheapest authenticated request that distinguishes a valid credential
    (2xx) from an invalid one (401/403). When a required field cannot be
    resolved, the probe is skipped and the missing-credential error is returned
    directly. The probe result is persisted on the active integration row.
    """
    await require_tenant_admin_principal(current_user, detail="This endpoint requires a tenant admin principal.")
    spec = _require_known_integration(integration_id)
    tenant_id = current_user.tenant_name
    if _uses_native_provisioning(spec):
        try:
            result = await get_native_integration_provisioning_service().test_connection(integration_id, tenant_id)
            return IntegrationTestResponse(ok=result.ok, error=result.error)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    if _uses_managed_oauth_installation(spec):
        return await _test_managed_oauth_integration(spec, tenant_id)

    ok = True
    error: str | None = None
    try:
        credential_resolver = get_credential_resolver()
        credentials: dict[str, str] = {}
        unresolved: list[str] = []
        for field in spec.fields:
            resolved = await credential_resolver.resolve_api_key(field.key_id, tenant_id)
            if resolved.secret_value:
                credentials[field.field_id] = resolved.secret_value
            elif field.default is not None:
                # Optional fields (e.g. reddit user_agent) carry a runtime
                # default the consuming tool falls back to; the probe uses it too.
                credentials[field.field_id] = field.default
            elif field.required:
                unresolved.append(field.field_id)

        if unresolved:
            ok = False
            error = f"No credential resolves for field(s): {', '.join(sorted(unresolved))}"
        else:
            probe_result = await run_integration_probe(integration_id, credentials)
            ok = probe_result.ok
            # The probe layer already sanitizes every error string (see
            # framework.integrations.probes); the result carries no credential.
            error = probe_result.error
    except RuntimeError as exc:
        # Fail-closed decrypt errors surface here; never echo key material.
        ok = False
        error = redact_text(str(exc))
        logger.warning(
            f"Integration test failed to resolve credentials for {tenant_id}/{integration_id}",
            event="integration.test.resolve_failed",
            data={"integration_id": integration_id},
        )
    except (KeyError, ValueError) as exc:
        # Probe input/registry drift: a probe read a field the spec did not
        # supply (KeyError) or no probe exists for a spec id (ValueError from
        # run_integration_probe). Fail closed with a sanitized, generic error
        # rather than letting it surface as a raw 500. The message is redacted
        # for defense in depth even though it carries no credential material.
        ok = False
        error = "Integration probe could not run due to an internal configuration error."
        logger.warning(
            f"Integration test probe drift for {tenant_id}/{integration_id}",
            event="integration.test.probe_drift",
            data={"integration_id": integration_id, "error_type": type(exc).__name__},
        )

    persisted_status = INTEGRATION_STATUS_CONNECTED if ok else INTEGRATION_STATUS_ERROR
    try:
        persisted = await get_tenant_external_api_key_service().set_integration_probe_result(
            tenant_id=tenant_id,
            integration_id=integration_id,
            status=persisted_status,
            last_test_error=error,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not persisted:
        # No active tenant integration row exists (e.g. resolution succeeded via
        # platform env keys only), so the probe result was not recorded. The
        # GET/LIST status will still read 'unconfigured' with no last_tested_at;
        # surface the divergence rather than letting it pass silently.
        logger.warning(
            f"Integration test probe result not persisted for {tenant_id}/{integration_id}; "
            "no active tenant integration row to record it on.",
            event="integration.test.probe_not_persisted",
            data={"integration_id": integration_id, "probe_status": persisted_status},
        )

    return IntegrationTestResponse(ok=ok, error=error)


@router.post("/{integration_id}/install", response_model=IntegrationInstallResponse)
async def install_integration(
    integration_id: str = Path(..., min_length=1, max_length=64),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> IntegrationInstallResponse:
    """Install a native manifest-backed integration by converging existing code capabilities."""
    await require_tenant_admin_principal(current_user, detail="This endpoint requires a tenant admin principal.")
    spec = _require_known_integration(integration_id)
    if spec.uses_external_api_keys:
        raise HTTPException(
            status_code=400,
            detail=f"Integration {integration_id!r} is configured by saving credentials, not catalog install.",
        )
    if not _uses_native_provisioning(spec):
        raise HTTPException(
            status_code=400,
            detail=f"Integration {integration_id!r} is managed through its dedicated OAuth endpoints.",
        )
    try:
        result = await get_native_integration_provisioning_service().install(integration_id, current_user.tenant_name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - native install failures must not expose raw backend details
        await _invalidate_native_integration_caches_best_effort("failed native integration install")
        logger.error(
            f"Native integration install failed for {current_user.tenant_name}/{integration_id}: "
            f"{redact_text(str(exc), max_chars=500)}",
            event="native_integration.install_failed",
            data={"integration_id": integration_id, "error_type": type(exc).__name__},
        )
        raise HTTPException(status_code=500, detail="Native integration install failed.") from exc
    await _invalidate_native_integration_caches("native integration install")
    status = await _integration_status_or_404(current_user.tenant_name, integration_id)
    integration = _integration_response(status, native_state=result.state)
    provisioned_binding_count = len(result.provisioned_tool_names) + len(result.provisioned_agent_names)
    if provisioned_binding_count:
        message = (
            f"Integration '{spec.display_name}' installed {provisioned_binding_count} new catalog bindings "
            f"with state '{result.state.provisioning.state}'."
        )
    else:
        message = (
            f"Integration '{spec.display_name}' is already installed with state '{result.state.provisioning.state}'."
        )
    return IntegrationInstallResponse(
        integration=integration,
        message=message,
        provisioned_tool_names=list(result.provisioned_tool_names),
        provisioned_agent_names=list(result.provisioned_agent_names),
    )


@router.delete("/{integration_id}", response_model=SuccessResponse)
async def delete_integration(
    integration_id: str = Path(..., min_length=1, max_length=64),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> SuccessResponse:
    """Soft-delete a tenant integration's stored credentials."""
    await require_tenant_admin_principal(current_user, detail="This endpoint requires a tenant admin principal.")
    _require_external_api_key_integration(integration_id)
    try:
        deleted = await get_tenant_external_api_key_service().delete_integration(
            tenant_id=current_user.tenant_name,
            integration_id=integration_id,
            user_id=current_user.user_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if deleted:
        await invalidate_agent_runtime_cache(
            "integration credential delete",
            registry_factory=get_agent_registry,
            raise_on_failure=False,
        )
    return SuccessResponse(success=True)
