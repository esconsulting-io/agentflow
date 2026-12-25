"""Tenant integration catalog and credential management API.

Code-managed providers (Slack, Snowflake, Perplexity, and others) and
tenant-defined HTTP APIs share this catalog. Custom APIs project reviewed
operations into the existing tool and agent-assignment rails.

API keys are workspace connections (:mod:`framework.connections.workspace_keys`):
the workspace's own saved key, or the deployment's platform key while the
workspace has none and the deployment supplies one.

Every route requires a tenant-admin principal (same guard as the LLM-config
endpoints). Secret values are never echoed back; only non-secret descriptors
(``last_four``, configuration state) are returned.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import datetime
import json
from typing import Annotated, Any, Literal, cast
import uuid

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field

from agentflow_core.app.api_errors import ApiError, legacy_detail_message
from agentflow_core.app.authorization import TENANT_ADMIN, authorize
from agentflow_core.app.endpoints.principal_guards import require_tenant_admin_principal
from agentflow_core.app.endpoints.request_context import set_request_tool_context, set_resolved_request_tool_context
from agentflow_core.app.endpoints.shared import SuccessResponse, get_agent_registry, invalidate_agent_runtime_cache
from agentflow_core.app.middleware.auth import get_current_principal, security
from agentflow_core.catalog_exposure import is_tool_exposed_in_catalog
from agentflow_core.connections.key_provider import ConnectionSecretDecryptionError
from agentflow_core.connections.workspace_keys import (
    INTEGRATION_STATUS_CONFIGURED,
    INTEGRATION_STATUS_ERROR,
    INTEGRATION_STATUS_UNCONFIGURED,
    IntegrationStatus,
    WorkspaceApiKeyUnavailable,
    delete_workspace_api_key,
    list_integration_statuses,
    record_stored_key_check,
    resolve_workspace_api_key,
    save_workspace_api_key,
)
from agentflow_core.database._sqlstate import PG_UNIQUE_VIOLATION, sqlstate
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.database.errors import ConstraintViolation
from agentflow_core.error_codes import ErrorCode
from agentflow_core.exceptions import ToolError
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.integrations.availability import get_integration_availability
from agentflow_core.integrations.custom_api_catalog import CustomApiIntegrationRecord
from agentflow_core.integrations.custom_api_connection import test_custom_api_connection
from agentflow_core.integrations.custom_api_models import custom_api_storage_integration_id
from agentflow_core.integrations.native_provisioning import (
    NativeIntegrationAuditUnavailable,
    NativeIntegrationInstallUnconfirmed,
    NativeIntegrationState,
    get_native_integration_provisioning_service,
)
from agentflow_core.integrations.probes import run_integration_probe
from agentflow_core.integrations.shared_actions import execute_shared_integration_action
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.provider_catalog.availability_types import IntegrationAvailability
from agentflow_core.provider_catalog.integrations import (
    INTEGRATION_SPECS,
    IntegrationField,
    IntegrationManifest,
    integration_providers_for_capability,
)
from agentflow_core.security.redaction import redact_text
from agentflow_core.slack.slack_integration_service import get_slack_integration_service
from agentflow_core.tools.custom_api_service import CustomApiRevisionConflict, get_custom_api_integration_service
from agentflow_core.tools.registry import tool_registry
from agentflow_core.utils.async_tasks import bounded_gather
from agentflow_core.utils.db_session import session_scope
from agentflow_core.utils.display_name import resolve_tool_display_name
from agentflow_core.utils.json_types import JsonObject

router = APIRouter(prefix="/integrations", tags=["integrations"])
_TENANT_ADMIN_GATE = authorize(
    TENANT_ADMIN, detail="This endpoint requires a tenant admin principal.", principal=Depends(get_current_principal)
)
logger = get_logger()

IntegrationSource = Literal["tenant", "platform", "default", "managed_secret", "shared", "none"]
_INTEGRATION_SOURCES: frozenset[str] = frozenset({"tenant", "platform", "default", "managed_secret", "shared", "none"})


@asynccontextmanager
async def _tenant_session(tenant_id: str):
    async with tenant_context(tenant_id), session_scope(await get_database(), None) as session:
        yield session


async def _integration_statuses(tenant_id: str) -> list[IntegrationStatus]:
    async with _tenant_session(tenant_id) as session:
        return await list_integration_statuses(session)


def _is_custom_integration_id(value: str) -> bool:
    try:
        uuid.UUID(value)
    except (TypeError, ValueError):
        return False
    return True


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
    default: str | None = None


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


class IntegrationUnlockedToolResponse(BaseModel):
    """A code-defined tool that requires this integration, directly or through a capability it declares."""

    tool_name: str
    display_name: str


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
    kind: Literal["first_party", "custom_api"] = "first_party"
    slug: str | None = None
    display_name: str
    category: str
    description: str
    docs_url: str | None = None
    auth_scheme: str
    credential_mode: str
    capabilities: list[str]
    fields: list[IntegrationFieldSpecResponse]
    tool_bindings: list[IntegrationToolBindingResponse]
    agent_bindings: list[IntegrationAgentBindingResponse]
    unlocks_tools: list[IntegrationUnlockedToolResponse] = Field(
        description="Code-defined tools that cannot run until this integration is configured."
    )
    testable: bool = Field(description="POST /integrations/{id}/test runs a live connection test for it.")
    availability: IntegrationAvailabilityResponse
    provisioning: IntegrationProvisioningResponse | None = None
    configured: bool
    source: str  # "tenant" | "platform" | "managed_secret" | "none"
    field_status: list[IntegrationFieldStatusResponse]
    status: str
    last_tested_at: datetime | None = None
    last_test_error: str | None = None
    base_url: str | None = None
    auth_header_name: str | None = None
    auth_query_param: str | None = None
    test_method: Literal["GET", "HEAD"] = "GET"
    test_path: str | None = None
    operation_count: int = 0
    revision: int | None = None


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


class CustomApiParameterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    name: str
    location: Literal["path", "query"]
    required: bool
    schema_: dict[str, Any] = Field(alias="schema")

    def to_service_dict(self) -> JsonObject:
        return {"name": self.name, "location": self.location, "required": self.required, "schema": self.schema_}


class CustomApiOperationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    key: str
    description: str
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
    path: str
    parameters: list[CustomApiParameterRequest] = Field(default_factory=list, max_length=100)
    request_body_schema: dict[str, Any] | None = None
    request_body_required: bool = False

    def to_service_dict(self) -> JsonObject:
        return {
            "key": self.key,
            "description": self.description,
            "method": self.method,
            "path": self.path,
            "parameters": [parameter.to_service_dict() for parameter in self.parameters],
            "request_body_schema": self.request_body_schema,
            "request_body_required": self.request_body_required,
        }


class CustomApiIntegrationCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    slug: str
    display_name: str
    description: str
    base_url: str
    auth_type: Literal["api_key", "bearer", "api_key_query", "none"]
    auth_header_name: str | None = None
    auth_query_param: str | None = None
    test_method: Literal["GET", "HEAD"] = "GET"
    test_path: str | None = None
    api_key: str | None = None
    operations: list[CustomApiOperationRequest] = Field(default_factory=list, max_length=100)
    agent_ids: list[str] = Field(default_factory=list, max_length=100)


class CustomApiIntegrationUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    expected_revision: int = Field(ge=1)
    display_name: str
    description: str
    base_url: str
    auth_header_name: str | None = None
    test_path: str | None = None


class CustomApiOperationsReplaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    expected_revision: int = Field(ge=1)
    operations: list[CustomApiOperationRequest] = Field(max_length=100)
    agent_ids: list[str] = Field(default_factory=list, max_length=100)


def _validate_save_integration_payload(payload: Any) -> dict[str, str]:
    """Validate the secret-bearing save body without echoing rejected values."""
    if not isinstance(payload, dict):
        raise ApiError(400, ErrorCode.INTEGRATION_REQUEST_INVALID, "Request body must be a JSON object.")

    extra_fields = sorted(set(payload) - {"credentials"})
    if extra_fields:
        raise ApiError(
            400, ErrorCode.INTEGRATION_REQUEST_INVALID, f"Unsupported request field(s): {', '.join(extra_fields)}"
        )

    if "credentials" not in payload:
        raise ApiError(400, ErrorCode.INTEGRATION_CREDENTIALS_INVALID, "Request body requires credentials.")

    raw_credentials = payload["credentials"]
    if not isinstance(raw_credentials, dict):
        raise ApiError(
            400,
            ErrorCode.INTEGRATION_CREDENTIALS_INVALID,
            "credentials must be an object mapping field ids to string values.",
        )

    credentials: dict[str, str] = {}
    for field_id, raw_value in raw_credentials.items():
        if not isinstance(field_id, str) or not field_id:
            raise ApiError(
                400, ErrorCode.INTEGRATION_CREDENTIALS_INVALID, "Credential field ids must be non-empty strings."
            )
        if not isinstance(raw_value, str):
            raise ApiError(
                400, ErrorCode.INTEGRATION_CREDENTIALS_INVALID, f"Credential field {field_id!r} must be a string."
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
    """The source of the credential the integration uses: native providers report their managed credential."""
    if native_state is not None:
        return native_state.availability.source
    return status.source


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
        enabled_tool_names=[name for name in provisioning.enabled_tool_names if is_tool_exposed_in_catalog(name)],
        disabled_tool_names=[name for name in provisioning.disabled_tool_names if is_tool_exposed_in_catalog(name)],
        missing_tool_names=[name for name in provisioning.missing_tool_names if is_tool_exposed_in_catalog(name)],
        enabled_agent_names=list(provisioning.enabled_agent_names),
        disabled_agent_names=list(provisioning.disabled_agent_names),
        missing_agent_names=list(provisioning.missing_agent_names),
    )


def _tools_unlocked_by_integration() -> dict[str, list[IntegrationUnlockedToolResponse]]:
    """Map each first-party integration id to the catalog tools whose required dependencies name it.

    A provider dependency names its integration; a capability-only dependency names every integration whose manifest
    declares that capability. Built from one pass over the code tool registry.
    """
    unlocked: dict[str, list[IntegrationUnlockedToolResponse]] = defaultdict(list)
    for tool in tool_registry.list_all_tools():
        if not is_tool_exposed_in_catalog(tool.name):
            continue
        integration_ids: set[str] = set()
        for dependency in tool.integration_dependencies:
            if not dependency.required or not dependency.catalog_visible:
                continue
            if dependency.provider_id is None:
                integration_ids.update(integration_providers_for_capability(cast(str, dependency.capability)))
            elif dependency.provider_id in INTEGRATION_SPECS:
                integration_ids.add(dependency.provider_id)
        entry = IntegrationUnlockedToolResponse(
            tool_name=tool.name,
            display_name=resolve_tool_display_name(name=tool.name, decorator_label=tool.label),
        )
        for integration_id in integration_ids:
            unlocked[integration_id].append(entry)
    return {
        integration_id: sorted(entries, key=lambda entry: (entry.display_name.lower(), entry.tool_name))
        for integration_id, entries in unlocked.items()
    }


def _is_testable(spec: IntegrationManifest) -> bool:
    """Whether ``test_integration`` runs a live connection test for this manifest."""
    if _uses_native_provisioning(spec):
        return True
    if _uses_managed_oauth_installation(spec):
        return spec.probe is not None or spec.provider_id == "slack_agent"
    return spec.probe is not None


def _integration_response(
    status: IntegrationStatus,
    *,
    unlocked_tools: dict[str, list[IntegrationUnlockedToolResponse]],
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
            help=field.description,
            default=field.default,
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
    configured = status.configured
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
            IntegrationToolBindingResponse(**binding_payload)
            for binding_payload in spec.tool_bindings_to_dicts()
            if is_tool_exposed_in_catalog(binding_payload["tool_name"])
        ],
        agent_bindings=[
            IntegrationAgentBindingResponse(**binding_payload) for binding_payload in spec.agent_bindings_to_dicts()
        ],
        unlocks_tools=unlocked_tools.get(status.integration_id, []),
        testable=_is_testable(spec),
        availability=availability,
        provisioning=provisioning,
        configured=configured,
        source=source,
        field_status=field_status,
        status=integration_status,
        last_tested_at=status.last_tested_at,
        last_test_error=status.last_test_error,
    )


def _custom_api_test_method(value: str) -> Literal["GET", "HEAD"]:
    """The stored probe method; ``check_custom_api_test_method`` admits only these two."""
    if value == "GET" or value == "HEAD":
        return value
    raise ValueError(f"Stored custom API test_method {value!r} is not GET or HEAD")


def _custom_integration_response(record: CustomApiIntegrationRecord) -> IntegrationResponse:
    field = IntegrationFieldSpecResponse(
        id="api_key",
        label="API key",
        secret=True,
        required=True,
        placeholder=None,
        help=f"Sent in the {record.auth_header_name} header." if record.auth_header_name else None,
    )
    fields = [field] if record.auth_type != "none" else []
    field_status = (
        [
            IntegrationFieldStatusResponse(
                id="api_key",
                configured=record.configured,
                last_four=record.last_four,
                source="tenant" if record.configured else "none",
            )
        ]
        if fields
        else []
    )
    source: IntegrationSource = "tenant" if fields and record.configured else "none"
    return IntegrationResponse(
        id=record.id,
        kind="custom_api",
        display_name=record.display_name,
        category="Custom API",
        description=record.description,
        auth_scheme=record.auth_type,
        credential_mode="tenant_api",
        capabilities=["http_api"],
        fields=fields,
        tool_bindings=[
            IntegrationToolBindingResponse(tool_name=tool_name, agent_name=agent_id)
            for tool_name, agent_id in record.tool_bindings
            if is_tool_exposed_in_catalog(tool_name)
        ],
        agent_bindings=[],
        unlocks_tools=[],
        testable=True,
        availability=_availability_response(configured=record.configured, source=source),
        configured=record.configured,
        source=source,
        field_status=field_status,
        status=record.status,
        last_tested_at=record.last_tested_at,
        last_test_error=record.last_test_error,
        slug=record.slug,
        auth_query_param=record.auth_query_param,
        test_method=_custom_api_test_method(record.test_method),
        test_path=record.test_path,
        base_url=record.base_url,
        auth_header_name=record.auth_header_name,
        operation_count=len(
            {tool_name for tool_name, _agent_id in record.tool_bindings if is_tool_exposed_in_catalog(tool_name)}
        ),
        revision=record.revision,
    )


def _require_known_integration(integration_id: str) -> IntegrationManifest:
    spec = INTEGRATION_SPECS.get(integration_id)
    if spec is None:
        raise ApiError(404, ErrorCode.INTEGRATION_NOT_FOUND, f"Unknown integration id {integration_id!r}.")
    return spec


def _require_external_api_key_integration(integration_id: str) -> IntegrationManifest:
    spec = _require_known_integration(integration_id)
    if not spec.uses_external_api_keys:
        raise ApiError(
            400,
            ErrorCode.INTEGRATION_CREDENTIAL_UPDATE_UNSUPPORTED,
            f"Integration {integration_id!r} does not support credential updates through this endpoint.",
        )
    return spec


async def _integration_status_or_404(tenant_id: str, integration_id: str) -> IntegrationStatus:
    _require_known_integration(integration_id)
    statuses = await _integration_statuses(tenant_id)
    for status in statuses:
        if status.integration_id == integration_id:
            return status
    # ``list_integration_statuses`` always returns a row per spec; a miss here
    # means the spec drifted from the service and must surface, not 404.
    raise ApiError(
        500, ErrorCode.INTEGRATION_STATUS_UNAVAILABLE, f"Integration {integration_id!r} status could not be resolved."
    )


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
    resolved = await bounded_gather(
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
            exc_info=True,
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
    resolved = await bounded_gather(
        *(get_integration_availability(integration_id, tenant_id=tenant_id) for integration_id in integration_ids),
    )
    return dict(zip(integration_ids, resolved, strict=True))


async def _test_managed_oauth_integration(
    spec: IntegrationManifest,
    tenant_id: str,
) -> IntegrationTestResponse:
    if spec.probe is not None:
        # Managed connections own their credentials; the registered read-only
        # probe uses this authenticated request, never a fabricated key or bot.
        result = await run_integration_probe(spec.provider_id, {})
        return IntegrationTestResponse(
            ok=result.ok,
            error=redact_text(result.error, max_chars=500) if result.error is not None else None,
        )
    if spec.provider_id != "slack_agent":
        raise ApiError(
            400,
            ErrorCode.INTEGRATION_TEST_UNSUPPORTED,
            f"Managed OAuth integration {spec.provider_id!r} does not support connection tests.",
        )

    availability = await get_integration_availability(spec.provider_id, tenant_id=tenant_id)
    if not availability.configured:
        return IntegrationTestResponse(ok=False, error=availability.reason)
    if availability.source == "shared":
        try:
            await execute_shared_integration_action(
                provider_id="slack",
                capability="channels_read",
                action="slack.conversations.list",
                payload={},
                tool_name="test_slack_connection",
            )
        except ToolError as exc:
            return IntegrationTestResponse(ok=False, error=redact_text(exc.message, max_chars=500))
        return IntegrationTestResponse(ok=True)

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
            exc_info=True,
        )
        return IntegrationTestResponse(ok=False, error=error)
    return IntegrationTestResponse(ok=result.ok, error=result.error)


async def _invalidate_integration_caches(operation: str) -> None:
    try:
        tool_registry.invalidate_tenant_state()
        await invalidate_agent_runtime_cache(operation, registry_factory=get_agent_registry)
    except Exception as exc:
        logger.error(
            f"Integration mutation committed but cache invalidation failed after {operation}: "
            f"{redact_text(str(exc), max_chars=500)}",
            event="integration.cache_invalidation_failed",
            data={"operation": operation},
            exc_info=True,
        )
        raise ApiError(
            500,
            ErrorCode.INTEGRATION_CACHE_INVALIDATION_FAILED,
            "Integration mutation committed but cache invalidation failed",
        ) from exc


async def _invalidate_integration_caches_best_effort(operation: str) -> None:
    try:
        await _invalidate_integration_caches(operation)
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
    statuses, custom_integrations = await asyncio.gather(
        _integration_statuses(current_user.tenant_name),
        get_custom_api_integration_service().list_integrations(current_user.tenant_name),
    )
    native_states = await _native_states_for_statuses(statuses, current_user.tenant_name)
    managed_oauth_availabilities = await _managed_oauth_availabilities_for_statuses(statuses, current_user.tenant_name)
    unlocked_tools = _tools_unlocked_by_integration()
    return IntegrationListResponse(
        integrations=[
            _integration_response(
                status,
                unlocked_tools=unlocked_tools,
                native_state=native_states.get(status.integration_id),
                runtime_availability=managed_oauth_availabilities.get(status.integration_id),
            )
            for status in statuses
        ]
        + [_custom_integration_response(record) for record in custom_integrations]
    )


@router.post("", response_model=IntegrationResponse, status_code=201, dependencies=[_TENANT_ADMIN_GATE])
async def create_custom_api_integration(
    payload: CustomApiIntegrationCreateRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> IntegrationResponse:
    """Create a tenant API definition and project its reviewed operations into tools."""
    try:
        record = await get_custom_api_integration_service().create_integration(
            tenant_id=current_user.tenant_name,
            slug=payload.slug,
            display_name=payload.display_name,
            description=payload.description,
            base_url=payload.base_url,
            auth_type=payload.auth_type,
            auth_query_param=payload.auth_query_param,
            test_method=payload.test_method,
            test_path=payload.test_path,
            auth_header_name=payload.auth_header_name,
            api_key=payload.api_key,
            operations=[operation.to_service_dict() for operation in payload.operations],
            agent_ids=payload.agent_ids,
            user_id=current_user.user_id,
            actor_principal_kind=current_user.principal_kind,
        )
    except (TypeError, ValueError) as exc:
        raise ApiError(400, ErrorCode.INTEGRATION_DEFINITION_INVALID, redact_text(str(exc))) from exc
    except ConstraintViolation as exc:
        if sqlstate(exc) != PG_UNIQUE_VIOLATION:
            raise
        raise ApiError(
            409,
            ErrorCode.INTEGRATION_NAME_TAKEN,
            "A custom API integration with this slug or generated tool name already exists.",
        ) from exc
    await _invalidate_integration_caches("custom API integration create")
    return _custom_integration_response(record)


@router.get("/{integration_id}", response_model=IntegrationResponse)
async def get_integration(
    integration_id: str = Path(..., min_length=1, max_length=64),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> IntegrationResponse:
    """Return a single integration with its per-tenant configuration status."""
    await require_tenant_admin_principal(current_user, detail="This endpoint requires a tenant admin principal.")
    await set_request_tool_context(current_user=current_user, credentials=credentials)
    if integration_id not in INTEGRATION_SPECS:
        if not _is_custom_integration_id(integration_id):
            raise ApiError(404, ErrorCode.INTEGRATION_NOT_FOUND, f"Unknown integration id {integration_id!r}.")
        custom = await get_custom_api_integration_service().get_integration(current_user.tenant_name, integration_id)
        if custom is None:
            raise ApiError(404, ErrorCode.INTEGRATION_NOT_FOUND, f"Unknown integration id {integration_id!r}.")
        return _custom_integration_response(custom)
    status = await _integration_status_or_404(current_user.tenant_name, integration_id)
    native_state = None
    runtime_availability = None
    spec = INTEGRATION_SPECS[integration_id]
    if _uses_native_provisioning(spec):
        native_state = await _safe_native_state(integration_id, current_user.tenant_name)
    elif _uses_managed_oauth_installation(spec):
        runtime_availability = await get_integration_availability(integration_id, tenant_id=current_user.tenant_name)
    return _integration_response(
        status,
        unlocked_tools=_tools_unlocked_by_integration(),
        native_state=native_state,
        runtime_availability=runtime_availability,
    )


@router.put("/{integration_id}", response_model=IntegrationResponse, dependencies=[_TENANT_ADMIN_GATE])
async def save_integration(
    request: Request,
    integration_id: str = Path(..., min_length=1, max_length=64),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> IntegrationResponse:
    """Replace an integration's credentials (full set of required fields)."""
    try:
        payload = await request.json()
    except ValueError as exc:
        raise ApiError(400, ErrorCode.INTEGRATION_REQUEST_INVALID, "Request body must be valid JSON.") from exc
    credentials = _validate_save_integration_payload(payload)

    if integration_id not in INTEGRATION_SPECS:
        if not _is_custom_integration_id(integration_id):
            raise ApiError(404, ErrorCode.INTEGRATION_NOT_FOUND, f"Unknown integration id {integration_id!r}.")
        if set(credentials) != {"api_key"}:
            raise ApiError(
                400, ErrorCode.INTEGRATION_CREDENTIALS_INVALID, "Custom API credentials must contain exactly api_key."
            )
        try:
            saved = await get_custom_api_integration_service().save_api_key(
                tenant_id=current_user.tenant_name,
                integration_id=integration_id,
                api_key=credentials["api_key"],
                user_id=current_user.user_id,
                actor_principal_kind=current_user.principal_kind,
            )
        except ValueError as exc:
            raise ApiError(400, ErrorCode.INTEGRATION_CREDENTIALS_INVALID, redact_text(str(exc))) from exc
        if not saved:
            raise ApiError(404, ErrorCode.INTEGRATION_NOT_FOUND, f"Unknown integration id {integration_id!r}.")
        await invalidate_agent_runtime_cache(
            "custom API credential save", registry_factory=get_agent_registry, raise_on_failure=False
        )
        custom = await get_custom_api_integration_service().get_integration(current_user.tenant_name, integration_id)
        if custom is None:
            raise ApiError(404, ErrorCode.INTEGRATION_NOT_FOUND, f"Unknown integration id {integration_id!r}.")
        return _custom_integration_response(custom)

    spec = _require_external_api_key_integration(integration_id)

    valid_field_ids = {field.field_id for field in spec.fields}
    unknown = sorted(set(credentials) - valid_field_ids)
    if unknown:
        allowed = ", ".join(sorted(valid_field_ids))
        raise ApiError(
            400,
            ErrorCode.INTEGRATION_CREDENTIALS_INVALID,
            f"Integration {integration_id!r} has no field(s) {unknown}. Allowed fields: {allowed}",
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
        raise ApiError(
            400,
            ErrorCode.INTEGRATION_CREDENTIALS_INVALID,
            f"Integration {integration_id!r} requires non-empty value(s) for: {', '.join(sorted(missing))}",
        )
    if blank:
        raise ApiError(
            400,
            ErrorCode.INTEGRATION_CREDENTIALS_INVALID,
            f"Integration {integration_id!r} received empty value(s) for: {', '.join(sorted(blank))}",
        )

    try:
        async with _tenant_session(current_user.tenant_name) as session:
            await save_workspace_api_key(
                session,
                provider_id=integration_id,
                fields=credentials,
                saved_by=current_user.user_id,
                audit_principal=current_user,
            )
            await session.commit()
    except ValueError as exc:
        raise ApiError(400, ErrorCode.INTEGRATION_CREDENTIALS_INVALID, redact_text(str(exc))) from exc

    await invalidate_agent_runtime_cache(
        "integration credential save",
        registry_factory=get_agent_registry,
        raise_on_failure=False,
    )
    status = await _integration_status_or_404(current_user.tenant_name, integration_id)
    return _integration_response(status, unlocked_tools=_tools_unlocked_by_integration())


async def _unsaved_test_credentials(request: Request, integration_id: str) -> dict[str, str] | None:
    """The optional ``{"credentials": {field_id: value}}`` test body; ``None`` when the request has no body.

    Only external-key integrations accept unsaved values, and only for their own non-empty fields. Rejections never
    echo a submitted value.
    """
    body = await request.body()
    if not body:
        return None
    try:
        payload = json.loads(body)
    except ValueError as exc:
        raise ApiError(400, ErrorCode.INTEGRATION_REQUEST_INVALID, "Request body must be valid JSON.") from exc
    credentials = _validate_save_integration_payload(payload)
    spec = INTEGRATION_SPECS.get(integration_id)
    if spec is None and not _is_custom_integration_id(integration_id):
        raise ApiError(404, ErrorCode.INTEGRATION_NOT_FOUND, f"Unknown integration id {integration_id!r}.")
    if spec is None or not spec.uses_external_api_keys:
        raise ApiError(
            422,
            ErrorCode.INTEGRATION_SAVED_CONNECTION_REQUIRED,
            f"Integration {integration_id!r} tests its saved connection only and does not accept credentials.",
        )
    field_ids = {field.field_id for field in spec.fields}
    unknown = sorted(set(credentials) - field_ids)
    if unknown:
        raise ApiError(
            422,
            ErrorCode.INTEGRATION_CREDENTIALS_INVALID,
            f"Integration {integration_id!r} has no field(s) {unknown}. Allowed fields: {', '.join(sorted(field_ids))}",
        )
    blank = sorted(field_id for field_id, value in credentials.items() if not value.strip())
    if blank:
        raise ApiError(
            422,
            ErrorCode.INTEGRATION_CREDENTIALS_INVALID,
            f"Integration {integration_id!r} received empty value(s) for: {', '.join(blank)}",
        )
    return credentials


@router.post("/{integration_id}/test", response_model=IntegrationTestResponse, dependencies=[_TENANT_ADMIN_GATE])
async def test_integration(
    request: Request,
    integration_id: Annotated[str, Path(min_length=1, max_length=64)],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    authorization: Annotated[HTTPAuthorizationCredentials | None, Depends(security)],
) -> IntegrationTestResponse:
    """Run a real live-connection probe against the integration's provider.

    Each field's underlying key id is resolved (tenant override or platform
    fallback) into a plaintext credential set, then a per-provider probe issues
    the cheapest authenticated request that distinguishes a valid credential
    (2xx) from an invalid one (401/403). When a required field cannot be
    resolved, the probe is skipped and the missing-credential error is returned
    directly. The probe result is persisted on the active integration row.

    An optional body ``{"credentials": {field_id: value}}`` tests unsaved values
    for an external-key integration: supplied fields replace their resolved
    values, the rest resolve as above, and nothing is persisted.
    """
    set_resolved_request_tool_context(
        current_user=current_user,
        credentials=authorization,
        is_tenant_admin=True,
    )
    unsaved_credentials = await _unsaved_test_credentials(request, integration_id)
    if integration_id not in INTEGRATION_SPECS:
        if not _is_custom_integration_id(integration_id):
            raise ApiError(404, ErrorCode.INTEGRATION_NOT_FOUND, f"Unknown integration id {integration_id!r}.")
        custom = await get_custom_api_integration_service().get_integration(current_user.tenant_name, integration_id)
        if custom is None:
            raise ApiError(404, ErrorCode.INTEGRATION_NOT_FOUND, f"Unknown integration id {integration_id!r}.")

        ok, error = await test_custom_api_connection(current_user.tenant_name, integration_id)
        async with _tenant_session(current_user.tenant_name) as session:
            await record_stored_key_check(
                session, provider_id=custom_api_storage_integration_id(custom.id), error=None if ok else error
            )
            await session.commit()
        return IntegrationTestResponse(ok=ok, error=error)
    spec = _require_known_integration(integration_id)
    tenant_id = current_user.tenant_name
    if _uses_native_provisioning(spec):
        try:
            result = await get_native_integration_provisioning_service().test_connection(integration_id, tenant_id)
            return IntegrationTestResponse(ok=result.ok, error=result.error)
        except ValueError as exc:
            raise ApiError(400, ErrorCode.INTEGRATION_TEST_INVALID, str(exc)) from exc
    if _uses_managed_oauth_installation(spec):
        return await _test_managed_oauth_integration(spec, tenant_id)

    ok = True
    error: str | None = None
    try:
        credentials = await _probe_credentials(spec, tenant_id, unsaved_credentials)
    except WorkspaceApiKeyUnavailable as exc:
        # The workspace has a key it cannot use (unreadable, incomplete or turned off); report why, never the key.
        credentials = None
        ok = False
        error = str(exc)
        logger.warning(
            f"Integration test found an unusable key for {tenant_id}/{integration_id}",
            event="integration.test.key_unusable",
            data={"integration_id": integration_id, "reason": exc.reason},
        )
    except (ConnectionSecretDecryptionError, ValueError) as exc:
        # A stored key that cannot be opened fails closed; never echo key material.
        credentials = None
        ok = False
        error = "The stored key could not be read; enter it again."
        logger.warning(
            f"Integration test failed to resolve credentials for {tenant_id}/{integration_id}",
            event="integration.test.resolve_failed",
            data={"integration_id": integration_id, "error_type": type(exc).__name__},
        )
    if credentials is not None:
        unresolved = sorted(
            field.field_id for field in spec.fields if field.required and field.field_id not in credentials
        )
        if unresolved:
            ok = False
            error = f"No credential resolves for field(s): {', '.join(unresolved)}"
        else:
            try:
                probe_result = await run_integration_probe(integration_id, credentials)
                ok = probe_result.ok
                # The probe layer already sanitizes every error string (see
                # framework.integrations.probes); the result carries no credential.
                error = probe_result.error
            except (KeyError, ValueError) as exc:
                # Probe input/registry drift: a probe read a field the spec did not supply (KeyError) or no probe
                # exists for a spec id (ValueError). Fail closed with a sanitized, generic error rather than a raw
                # 500.
                ok = False
                error = "Integration probe could not run due to an internal configuration error."
                logger.warning(
                    f"Integration test probe drift for {tenant_id}/{integration_id}",
                    event="integration.test.probe_drift",
                    data={"integration_id": integration_id, "error_type": type(exc).__name__},
                )

    if unsaved_credentials is not None:
        return IntegrationTestResponse(ok=ok, error=error)

    async with _tenant_session(tenant_id) as session:
        persisted = await record_stored_key_check(session, provider_id=integration_id, error=None if ok else error)
        await session.commit()
    if not persisted:
        # The workspace stores no key of its own (the platform key, or none, served the probe), so the result is
        # not recorded; GET/LIST keep reporting the stored-key status.
        logger.warning(
            f"Integration test probe result not persisted for {tenant_id}/{integration_id}; the workspace stores "
            "no key of its own.",
            event="integration.test.probe_not_persisted",
            data={"integration_id": integration_id, "probe_ok": ok},
        )

    return IntegrationTestResponse(ok=ok, error=error)


async def _probe_credentials(
    spec: IntegrationManifest, tenant_id: str, unsaved_credentials: dict[str, str] | None
) -> dict[str, str]:
    """The values a connection test sends: unsaved values first, then the provider's default key, then field
    defaults. A field none of them supplies is absent."""
    async with _tenant_session(tenant_id) as session:
        try:
            resolved = dict((await resolve_workspace_api_key(session, provider_id=spec.provider_id)).fields)
        except WorkspaceApiKeyUnavailable as exc:
            if exc.reason != "not_configured":
                raise
            resolved = {}
    credentials: dict[str, str] = {}
    for field in spec.fields:
        if unsaved_credentials is not None and field.field_id in unsaved_credentials:
            credentials[field.field_id] = unsaved_credentials[field.field_id]
        elif field.field_id in resolved:
            credentials[field.field_id] = resolved[field.field_id]
        elif field.default is not None:
            credentials[field.field_id] = field.default
    return credentials


@router.post(
    "/{integration_id}/install",
    response_model=IntegrationInstallResponse,
    responses={
        503: {"description": "Audit unavailable or install outcome unconfirmed; inspect detail before retrying."}
    },
    dependencies=[_TENANT_ADMIN_GATE],
)
async def install_integration(
    integration_id: str = Path(..., min_length=1, max_length=64),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> IntegrationInstallResponse:
    """Install a native manifest-backed integration by converging existing code capabilities."""
    spec = _require_known_integration(integration_id)
    if spec.uses_external_api_keys:
        raise ApiError(
            400,
            ErrorCode.INTEGRATION_CATALOG_INSTALL_UNSUPPORTED,
            f"Integration {integration_id!r} is configured by saving credentials, not catalog install.",
        )
    if not _uses_native_provisioning(spec):
        raise ApiError(
            400,
            ErrorCode.INTEGRATION_CATALOG_INSTALL_UNSUPPORTED,
            f"Integration {integration_id!r} is managed through its dedicated OAuth endpoints.",
        )
    if any(not is_tool_exposed_in_catalog(binding["tool_name"]) for binding in spec.tool_bindings_to_dicts()):
        raise ApiError(
            409, ErrorCode.INTEGRATION_INSTALL_UNAVAILABLE, "Integration is unavailable for catalog installation."
        )
    try:
        result = await get_native_integration_provisioning_service().install(
            integration_id, current_user.tenant_name, audit_principal=current_user
        )
    except NativeIntegrationAuditUnavailable as exc:
        logger.warning(
            "Native integration install not started: audit record unavailable",
            event="native_integration.install_audit_unavailable",
            data={"integration_id": integration_id},
            exc_info=True,
        )
        error_detail = {
            "error": "native_install_not_started",
            "message": "The install was not started because its audit record could not be written. Try again.",
        }
        raise ApiError(
            503,
            ErrorCode.NATIVE_INSTALL_NOT_STARTED,
            legacy_detail_message(error_detail),
            error_detail,
            legacy_detail=error_detail,
        ) from exc
    except NativeIntegrationInstallUnconfirmed as exc:
        await _invalidate_integration_caches_best_effort("unconfirmed native integration install")
        error_detail = {
            "error": "native_install_unconfirmed",
            "message": ("Installation may have completed. Refresh integration status before starting another install."),
            "operation_id": exc.operation_id,
        }
        raise ApiError(
            503,
            ErrorCode.NATIVE_INSTALL_UNCONFIRMED,
            legacy_detail_message(error_detail),
            error_detail,
            legacy_detail=error_detail,
        ) from exc
    except ValueError as exc:
        raise ApiError(400, ErrorCode.INTEGRATION_INSTALL_INVALID, redact_text(str(exc))) from exc
    except Exception as exc:  # noqa: BLE001 - native install failures must not expose raw backend details
        await _invalidate_integration_caches_best_effort("failed native integration install")
        logger.error(
            f"Native integration install failed for {current_user.tenant_name}/{integration_id}: "
            f"{redact_text(str(exc), max_chars=500)}",
            event="native_integration.install_failed",
            data={"integration_id": integration_id, "error_type": type(exc).__name__},
        )
        raise ApiError(
            500,
            ErrorCode.NATIVE_INSTALL_UNCONFIRMED,
            "Installation could not be confirmed. Refresh integration status before starting another install.",
        ) from exc
    await _invalidate_integration_caches("native integration install")
    status = await _integration_status_or_404(current_user.tenant_name, integration_id)
    integration = _integration_response(
        status, unlocked_tools=_tools_unlocked_by_integration(), native_state=result.state
    )
    exposed_provisioned_tool_names = [
        name for name in result.provisioned_tool_names if is_tool_exposed_in_catalog(name)
    ]
    provisioned_binding_count = len(exposed_provisioned_tool_names) + len(result.provisioned_agent_names)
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
        provisioned_tool_names=exposed_provisioned_tool_names,
        provisioned_agent_names=list(result.provisioned_agent_names),
    )


@router.patch("/{integration_id}", response_model=IntegrationResponse, dependencies=[_TENANT_ADMIN_GATE])
async def update_custom_api_integration(
    payload: CustomApiIntegrationUpdateRequest,
    integration_id: str = Path(..., min_length=1, max_length=64),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> IntegrationResponse:
    """Update mutable custom API metadata with optimistic concurrency."""
    if integration_id in INTEGRATION_SPECS:
        raise ApiError(400, ErrorCode.INTEGRATION_CODE_MANAGED, "First-party integration definitions are code-managed.")
    if not _is_custom_integration_id(integration_id):
        raise ApiError(404, ErrorCode.INTEGRATION_NOT_FOUND, f"Unknown integration id {integration_id!r}.")
    try:
        record = await get_custom_api_integration_service().update_integration(
            tenant_id=current_user.tenant_name,
            integration_id=integration_id,
            expected_revision=payload.expected_revision,
            display_name=payload.display_name,
            description=payload.description,
            base_url=payload.base_url,
            auth_header_name=payload.auth_header_name,
            user_id=current_user.user_id,
            actor_principal_kind=current_user.principal_kind,
            **cast(dict[str, Any], {"test_path": payload.test_path} if "test_path" in payload.model_fields_set else {}),
        )
    except CustomApiRevisionConflict as exc:
        raise ApiError(409, ErrorCode.INTEGRATION_REVISION_CONFLICT, redact_text(str(exc))) from exc
    except (ValueError, TypeError) as exc:
        raise ApiError(400, ErrorCode.INTEGRATION_DEFINITION_INVALID, redact_text(str(exc))) from exc
    if record is None:
        raise ApiError(404, ErrorCode.INTEGRATION_NOT_FOUND, f"Unknown integration id {integration_id!r}.")
    await _invalidate_integration_caches("custom API integration update")
    return _custom_integration_response(record)


@router.put("/{integration_id}/operations", response_model=IntegrationResponse, dependencies=[_TENANT_ADMIN_GATE])
async def replace_custom_api_operations(
    payload: CustomApiOperationsReplaceRequest,
    integration_id: str = Path(..., min_length=1, max_length=64),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> IntegrationResponse:
    """Atomically replace reviewed operations while preserving stable tool rows."""
    if integration_id in INTEGRATION_SPECS:
        raise ApiError(400, ErrorCode.INTEGRATION_CODE_MANAGED, "First-party integration operations are code-managed.")
    if not _is_custom_integration_id(integration_id):
        raise ApiError(404, ErrorCode.INTEGRATION_NOT_FOUND, f"Unknown integration id {integration_id!r}.")
    try:
        record = await get_custom_api_integration_service().replace_operations(
            tenant_id=current_user.tenant_name,
            integration_id=integration_id,
            expected_revision=payload.expected_revision,
            operations=[operation.to_service_dict() for operation in payload.operations],
            agent_ids=payload.agent_ids,
            user_id=current_user.user_id,
            actor_principal_kind=current_user.principal_kind,
        )
    except CustomApiRevisionConflict as exc:
        raise ApiError(409, ErrorCode.INTEGRATION_REVISION_CONFLICT, redact_text(str(exc))) from exc
    except (ValueError, TypeError) as exc:
        raise ApiError(400, ErrorCode.INTEGRATION_OPERATIONS_INVALID, redact_text(str(exc))) from exc
    if record is None:
        raise ApiError(404, ErrorCode.INTEGRATION_NOT_FOUND, f"Unknown integration id {integration_id!r}.")
    await _invalidate_integration_caches("custom API operations replace")
    return _custom_integration_response(record)


@router.delete("/{integration_id}", response_model=SuccessResponse, dependencies=[_TENANT_ADMIN_GATE])
async def delete_integration(
    integration_id: str = Path(..., min_length=1, max_length=64),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> SuccessResponse:
    """Delete the workspace's own key for an integration; the platform key, if offered, becomes the default."""
    if integration_id not in INTEGRATION_SPECS:
        if not _is_custom_integration_id(integration_id):
            raise ApiError(404, ErrorCode.INTEGRATION_NOT_FOUND, f"Unknown integration id {integration_id!r}.")
        try:
            deleted = await get_custom_api_integration_service().delete_integration(
                tenant_id=current_user.tenant_name,
                integration_id=integration_id,
                user_id=current_user.user_id,
                actor_principal_kind=current_user.principal_kind,
            )
        except (ValueError, TypeError) as exc:
            raise ApiError(400, ErrorCode.INTEGRATION_DELETE_INVALID, redact_text(str(exc))) from exc
        if not deleted:
            raise ApiError(404, ErrorCode.INTEGRATION_NOT_FOUND, f"Unknown integration id {integration_id!r}.")
        await _invalidate_integration_caches("custom API integration delete")
        return SuccessResponse(success=True)
    _require_external_api_key_integration(integration_id)
    async with _tenant_session(current_user.tenant_name) as session:
        deleted = await delete_workspace_api_key(session, provider_id=integration_id, audit_principal=current_user)
        await session.commit()
    if deleted:
        await invalidate_agent_runtime_cache(
            "integration credential delete",
            registry_factory=get_agent_registry,
            raise_on_failure=False,
        )
    return SuccessResponse(success=True)
