from __future__ import annotations

from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import integrations
import agentflow_core.bundled.tools.research.search_web  # noqa: F401 - registers search_web
import agentflow_core.bundled.tools.youtube.youtube_tools  # noqa: F401 - registers the YouTube tools
from agentflow_core.connections.key_provider import ConnectionSecretDecryptionError
from agentflow_core.connections.workspace_keys import (
    INTEGRATION_STATUS_CONFIGURED,
    INTEGRATION_STATUS_UNCONFIGURED,
    IntegrationFieldStatus,
    IntegrationStatus,
    WorkspaceApiKey,
    WorkspaceApiKeyUnavailable,
)
from agentflow_core.context.tool_context import get_auth_principal, get_bearer_token, get_tenant_id
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.extensions import register_catalog_exposure_policy
from agentflow_core.extensions.contributions import extension_contribution_registry
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.integrations import probes
from agentflow_core.integrations.custom_api_catalog import CustomApiIntegrationRecord
from agentflow_core.integrations.native_provisioners import (
    NativeAgentBindingState,
    NativeIntegrationAvailability,
    NativeIntegrationInstallResult,
    NativeIntegrationState,
    NativeIntegrationTestResult,
    NativeProvisioningState,
    NativeToolBindingState,
)
from agentflow_core.integrations.probes import ProbeResult
from agentflow_core.provider_catalog.availability_types import IntegrationAvailability
from agentflow_core.provider_catalog.integrations import (
    INTEGRATION_MANIFESTS,
    INTEGRATION_SPECS,
    IntegrationAgentBinding,
    IntegrationManifest,
    IntegrationProbeBinding,
    IntegrationToolBinding,
)
from agentflow_core.tools.custom_api_service import get_custom_api_integration_service
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

_NATIVE_PROVIDER_ID = "managed_warehouse"
_NATIVE_PROVIDER_NAME = "Managed Warehouse"
_NATIVE_TOOL_NAME = "list_tables"
_SECOND_NATIVE_TOOL_NAME = "query_tables"
_NATIVE_AGENT_NAME = "WarehouseAgent"
_NATIVE_CAPABILITY = "warehouse_analytics"
_NATIVE_AVAILABILITY_MESSAGE = "Managed warehouse credential is not configured."


@pytest.fixture(autouse=True)
def _managed_warehouse_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise provider-neutral native endpoints without a product-owned manifest."""
    monkeypatch.setitem(
        INTEGRATION_MANIFESTS,
        _NATIVE_PROVIDER_ID,
        IntegrationManifest(
            provider_id=_NATIVE_PROVIDER_ID,
            display_name=_NATIVE_PROVIDER_NAME,
            category="warehouse",
            description="Test-only managed warehouse integration.",
            auth_scheme="key_pair",
            fields=(),
            docs_url="https://example.com/managed-warehouse",
            probe=None,
            capabilities=(_NATIVE_CAPABILITY,),
            tool_bindings=(
                IntegrationToolBinding(
                    tool_name=_NATIVE_TOOL_NAME,
                    agent_name=_NATIVE_AGENT_NAME,
                    capability="schema_discovery",
                ),
                IntegrationToolBinding(
                    tool_name=_SECOND_NATIVE_TOOL_NAME,
                    agent_name=_NATIVE_AGENT_NAME,
                    capability="read_only_query",
                ),
            ),
            credential_mode="managed_key_pair",
            agent_bindings=(
                IntegrationAgentBinding(
                    agent_name=_NATIVE_AGENT_NAME,
                    binding_type="sub_agent",
                    parent_agent_name="MainAgent",
                ),
            ),
        ),
    )


@pytest.fixture(autouse=True)
def _empty_custom_api_catalog(monkeypatch):
    """Existing first-party endpoint tests do not require a tenant database."""
    service = get_custom_api_integration_service()
    monkeypatch.setattr(service, "list_integrations", AsyncMock(return_value=[]))


def _error_message(response, expected_code: str) -> str:
    """The specific code and message with its deprecated detail mirror."""
    body = response.json()
    assert body["code"] == expected_code
    assert response.headers["X-AgentFlow-Error-Code"] == expected_code
    assert body["detail"] == body["message"]
    return body["message"]


def _error_object(response, expected_code: str) -> dict:
    """A coded body whose error carries an object: ``details`` and the deprecated ``detail`` are that object."""
    body = response.json()
    assert body["code"] == expected_code
    assert response.headers["X-AgentFlow-Error-Code"] == expected_code
    assert body["message"] == body["details"]["message"]
    assert body["detail"] == body["details"]
    return body["details"]


def _build_test_app() -> FastAPI:
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(integrations.router, prefix="/api/v1")
    return app


async def _user_principal() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|user_123"),
        email="user@example.com",
        tenant_name="tenant-a",
        name="Example User",
        principal_type="user",
        token_scopes=["agentflow:admin"],
    )


async def _non_admin_user_principal() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|user_456"),
        email="member@example.com",
        tenant_name="tenant-a",
        name="Member User",
        principal_type="user",
        token_scopes=["read:stuff"],
    )


def _status_for(
    integration_id: str,
    *,
    tenant_fields: dict[str, str] | None = None,
    platform_fields: set[str] | None = None,
    status: str = INTEGRATION_STATUS_UNCONFIGURED,
    is_active: bool = False,
    last_test_error: str | None = None,
) -> IntegrationStatus:
    """The key state the workspace store reports for one integration.

    ``tenant_fields`` maps field_id -> last_four of the workspace's own key; ``platform_fields`` is the set of
    fields the deployment's platform key supplies. The workspace key is the default when it holds every required
    field, else the platform key when it does.
    """
    spec = INTEGRATION_SPECS[integration_id]
    tenant_fields = tenant_fields or {}
    platform_fields = platform_fields or set()
    field_statuses = tuple(
        IntegrationFieldStatus(
            field_id=field.field_id,
            key_id=field.key_id,
            display_name=field.display_name,
            description=field.description,
            tenant_configured=field.field_id in tenant_fields,
            platform_configured=field.field_id in platform_fields,
            last_four=tenant_fields.get(field.field_id),
        )
        for field in spec.fields
    )
    required = {field.field_id for field in spec.fields if field.required}
    tenant_complete = bool(required) and required <= set(tenant_fields)
    platform_complete = bool(required) and required <= platform_fields
    source = "tenant" if tenant_complete else "platform" if platform_complete else "none"
    return IntegrationStatus(
        integration_id=spec.integration_id,
        display_name=spec.display_name,
        category=spec.category,
        description=spec.description,
        configured=source != "none",
        source=source,
        status=status,
        is_active=is_active,
        last_tested_at=None,
        last_test_error=last_test_error,
        fields=field_statuses,
    )


def _all_statuses(overrides: dict[str, IntegrationStatus] | None = None) -> list[IntegrationStatus]:
    overrides = overrides or {}
    return [overrides.get(integration_id, _status_for(integration_id)) for integration_id in sorted(INTEGRATION_SPECS)]


def _resolved_api_key(
    secret_value: str | None,
    *,
    provider_id: str = "perplexity",
    source: str = "tenant",
    fields: dict[str, str] | None = None,
) -> WorkspaceApiKey | WorkspaceApiKeyUnavailable:
    """The provider's default key as the store resolves it; ``None`` means the workspace has no usable key."""
    if secret_value is None and fields is None:
        return WorkspaceApiKeyUnavailable(provider_id, "not_configured", "No key is configured for this workspace.")
    return WorkspaceApiKey(
        provider_id=provider_id,
        connection_id="00000000-0000-4000-8000-000000000001",
        source=source,
        fields=fields if fields is not None else {"api_key": secret_value},
    )


def _install_key_store(monkeypatch: pytest.MonkeyPatch, service) -> None:  # noqa: ANN001 - compact fake store
    """Route the endpoint's workspace key store through ``service``'s recorded mocks."""

    @asynccontextmanager
    async def session_factory():
        yield SimpleNamespace(commit=AsyncMock())

    async def statuses(_session):
        # The endpoint opens the session inside the caller's tenant context.
        return await service.list_integration_status(get_current_tenant())

    async def save(_session, *, provider_id: str, fields, saved_by: str, audit_principal):
        return await service.save_integration_credentials(
            provider_id=provider_id, fields=dict(fields), saved_by=saved_by, audit_principal=audit_principal
        )

    async def delete(_session, *, provider_id: str, audit_principal):
        return await service.delete_integration(provider_id=provider_id, audit_principal=audit_principal)

    async def record(_session, *, provider_id: str, error: str | None):
        return await service.set_integration_probe_result(provider_id=provider_id, error=error)

    monkeypatch.setattr(
        integrations, "get_database", AsyncMock(return_value=SimpleNamespace(async_session_factory=session_factory))
    )
    monkeypatch.setattr(integrations, "list_integration_statuses", statuses)
    monkeypatch.setattr(integrations, "save_workspace_api_key", save)
    monkeypatch.setattr(integrations, "delete_workspace_api_key", delete)
    monkeypatch.setattr(integrations, "record_stored_key_check", record)


def _custom_api_record() -> CustomApiIntegrationRecord:
    return CustomApiIntegrationRecord(
        id="18d0447a-8bca-47e7-a687-bdf757b86175",
        slug="orders",
        display_name="Orders API",
        description="Read tenant orders",
        base_url="https://api.example.com",
        auth_type="api_key",
        auth_header_name="X-Workspace-Key",
        revision=1,
        is_active=True,
        configured=True,
        last_four="cret",
        status=INTEGRATION_STATUS_CONFIGURED,
        last_tested_at=None,
        last_test_error=None,
        tool_bindings=(("api_orders_get_order", "MainAgent"),),
    )


def _resolver_with(
    *,
    return_value: WorkspaceApiKey | WorkspaceApiKeyUnavailable | None = None,
    side_effect=None,  # noqa: ANN001 - mirrors AsyncMock side_effect for compact endpoint tests.
) -> AsyncMock:
    if isinstance(return_value, WorkspaceApiKeyUnavailable):
        return AsyncMock(side_effect=return_value)
    return AsyncMock(return_value=return_value, side_effect=side_effect)


def _native_state(
    *,
    configured: bool = False,
    availability_message: str | None = _NATIVE_AVAILABILITY_MESSAGE,
    provisioning_state: str = "not_installed",
    installed: bool = False,
    enabled: bool = False,
    disabled: bool = False,
) -> NativeIntegrationState:
    return NativeIntegrationState(
        provider_id=_NATIVE_PROVIDER_ID,
        availability=NativeIntegrationAvailability(
            configured=configured,
            state="available" if configured else "not_configured",
            source="managed_secret" if configured else "none",
            message=None if configured else availability_message,
        ),
        provisioning=NativeProvisioningState(
            provider_id=_NATIVE_PROVIDER_ID,
            state=provisioning_state,
            installed=installed,
            enabled=enabled,
            disabled=disabled,
            tool_bindings=(
                NativeToolBindingState(
                    tool_name=_NATIVE_TOOL_NAME,
                    agent_name=_NATIVE_AGENT_NAME,
                    capability="schema_discovery",
                    tool_exists=installed,
                    tool_enabled=enabled,
                    assignment_exists=installed,
                    assignment_enabled=enabled,
                ),
            ),
            agent_bindings=(
                NativeAgentBindingState(
                    agent_name=_NATIVE_AGENT_NAME,
                    binding_type="sub_agent",
                    parent_agent_name="MainAgent",
                    agent_exists=installed,
                    relationship_exists=installed,
                    relationship_enabled=enabled,
                ),
            ),
        ),
    )


@pytest.fixture(autouse=True)
def _stub_native_integration_service(monkeypatch: pytest.MonkeyPatch):
    service = AsyncMock()
    service.get_state = AsyncMock(return_value=_native_state())
    service.install = AsyncMock(
        return_value=NativeIntegrationInstallResult(
            provider_id=_NATIVE_PROVIDER_ID,
            state=_native_state(configured=True, provisioning_state="enabled", installed=True, enabled=True),
            provisioned_tool_names=(_NATIVE_TOOL_NAME,),
            provisioned_agent_names=(_NATIVE_AGENT_NAME,),
        )
    )
    service.test_connection = AsyncMock(
        return_value=NativeIntegrationTestResult(
            ok=False,
            error=_NATIVE_AVAILABILITY_MESSAGE,
        )
    )
    monkeypatch.setattr(integrations, "get_native_integration_provisioning_service", lambda: service)
    return service


@pytest.fixture(autouse=True)
def _stub_managed_oauth_availability(monkeypatch: pytest.MonkeyPatch):
    async def fake_get_integration_availability(
        integration_id: str,
        *,
        tenant_id: str | None = None,
    ) -> IntegrationAvailability:
        assert integration_id == "slack_agent"
        assert tenant_id == "tenant-a"
        return IntegrationAvailability(
            integration_id="slack_agent",
            configured=False,
            source="none",
            status=INTEGRATION_STATUS_UNCONFIGURED,
            reason="Slack app credentials are not configured.",
        )

    monkeypatch.setattr(integrations, "get_integration_availability", fake_get_integration_availability)


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


def test_list_integrations_rejects_non_admin_user():
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _non_admin_user_principal
    client = TestClient(app)

    response = client.get("/api/v1/integrations")

    assert response.status_code == 403
    assert _error_message(response, "tenant_admin_required") == "This endpoint requires a tenant admin principal."


# ---------------------------------------------------------------------------
# GET list / get
# ---------------------------------------------------------------------------


def test_list_integrations_returns_per_tenant_status(monkeypatch, _stub_native_integration_service):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    service.list_integration_status = AsyncMock(
        return_value=_all_statuses(
            {
                "perplexity": _status_for(
                    "perplexity",
                    tenant_fields={"api_key": "wxyz"},
                    status=INTEGRATION_STATUS_CONFIGURED,
                    is_active=True,
                ),
                "newsapi": _status_for("newsapi", platform_fields={"api_key"}),
            }
        )
    )
    _install_key_store(monkeypatch, service)

    response = client.get("/api/v1/integrations")

    assert response.status_code == 200
    body = response.json()
    by_id = {item["id"]: item for item in body["integrations"]}
    # One entry per spec, sorted by integration id.
    assert [item["id"] for item in body["integrations"]] == sorted(INTEGRATION_SPECS)

    perplexity = by_id["perplexity"]
    assert perplexity["source"] == "tenant"
    assert perplexity["configured"] is True
    assert perplexity["status"] == INTEGRATION_STATUS_CONFIGURED
    assert perplexity["docs_url"] == "https://docs.perplexity.ai/docs/getting-started/overview"
    assert perplexity["field_status"][0] == {
        "id": "api_key",
        "configured": True,
        "last_four": "wxyz",
        "source": "tenant",
    }

    newsapi = by_id["newsapi"]
    assert newsapi["source"] == "platform"
    assert newsapi["configured"] is True
    assert newsapi["field_status"][0]["source"] == "platform"

    youtube = by_id["youtube"]
    assert youtube["source"] == "none"
    assert youtube["configured"] is False

    native = by_id[_NATIVE_PROVIDER_ID]
    assert native["auth_scheme"] == "key_pair"
    assert native["credential_mode"] == "managed_key_pair"
    assert native["fields"] == []
    assert native["field_status"] == []
    assert native["source"] == "none"
    assert native["configured"] is False
    assert native["availability"] == {
        "configured": False,
        "state": "not_configured",
        "source": "none",
        "message": _NATIVE_AVAILABILITY_MESSAGE,
    }
    assert native["provisioning"] == {
        "state": "not_installed",
        "installed": False,
        "enabled": False,
        "disabled": False,
        "enabled_tool_names": [],
        "disabled_tool_names": [],
        "missing_tool_names": [_NATIVE_TOOL_NAME],
        "enabled_agent_names": [],
        "disabled_agent_names": [],
        "missing_agent_names": [_NATIVE_AGENT_NAME],
    }
    assert native["capabilities"] == [_NATIVE_CAPABILITY]
    assert native["agent_bindings"] == [
        {
            "agent_name": _NATIVE_AGENT_NAME,
            "binding_type": "sub_agent",
            "parent_agent_name": "MainAgent",
        }
    ]
    assert native["tool_bindings"] == [
        {
            "tool_name": _NATIVE_TOOL_NAME,
            "agent_name": _NATIVE_AGENT_NAME,
            "capability": "schema_discovery",
        },
        {
            "tool_name": _SECOND_NATIVE_TOOL_NAME,
            "agent_name": _NATIVE_AGENT_NAME,
            "capability": "read_only_query",
        },
    ]
    _stub_native_integration_service.get_state.assert_awaited_once_with(_NATIVE_PROVIDER_ID, "tenant-a")

    slack = by_id["slack_agent"]
    assert slack["auth_scheme"] == "oauth_authorization_code"
    assert slack["credential_mode"] == "managed_oauth_installation"
    assert slack["fields"] == []
    assert slack["field_status"] == []
    assert slack["source"] == "none"
    assert slack["configured"] is False
    assert slack["availability"] == {
        "configured": False,
        "state": "not_configured",
        "source": "none",
        "message": "Slack app credentials are not configured.",
    }
    assert slack["provisioning"] is None
    assert slack["agent_bindings"] == [
        {
            "agent_name": "SlackAgent",
            "binding_type": "sub_agent",
            "parent_agent_name": None,
        }
    ]
    assert slack["tool_bindings"] == []

    reddit = by_id["reddit"]
    assert {field["id"] for field in reddit["fields"]} == {"client_id", "client_secret", "user_agent"}
    # The reddit user_agent field is public (not a secret).
    secret_by_field = {field["id"]: field["secret"] for field in reddit["fields"]}
    assert secret_by_field["user_agent"] is False
    assert secret_by_field["client_id"] is True
    assert secret_by_field["client_secret"] is True
    # user_agent is optional (tool supplies a runtime default); the others are required.
    required_by_field = {field["id"]: field["required"] for field in reddit["fields"]}
    assert required_by_field["user_agent"] is False
    assert required_by_field["client_id"] is True
    assert required_by_field["client_secret"] is True
    assert [(field["label"], field["default"]) for field in reddit["fields"]] == [
        ("Client ID", None),
        ("Client secret", None),
        ("User agent", "AccountResearch/1.0"),
    ]
    assert perplexity["fields"] == [
        {
            "id": "api_key",
            "label": "API key",
            "secret": True,
            "required": True,
            "placeholder": None,
            "help": "The API key from your Perplexity API settings.",
            "default": None,
        }
    ]

    # Each integration lists the catalog tools whose required dependency it satisfies: a provider dependency names
    # its integration, the capability-only search_web dependency names every web search integration.
    search_web = {"tool_name": "search_web", "display_name": "Search Web"}
    assert {integration_id: by_id[integration_id]["unlocks_tools"] for integration_id in by_id} == {
        **{integration_id: [] for integration_id in by_id},
        "perplexity": [search_web],
        "exa": [search_web],
        "parallel": [search_web],
        "youtube": [
            {"tool_name": "list_youtube_videos", "display_name": "Get Video Details"},
            {"tool_name": "search_youtube_videos", "display_name": "Search YouTube"},
        ],
    }
    assert {integration_id for integration_id, item in by_id.items() if not item["testable"]} == set()
    assert (by_id["perplexity"]["capabilities"], by_id["youtube"]["capabilities"]) == (
        ["web_search"],
        ["video_search", "video_details"],
    )
    service.list_integration_status.assert_awaited_once_with("tenant-a")


def test_list_integrations_appends_custom_api_catalog_entries(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    first_party_service = AsyncMock()
    first_party_service.list_integration_status = AsyncMock(return_value=[])
    _install_key_store(monkeypatch, first_party_service)
    custom_service = get_custom_api_integration_service()
    custom_service.list_integrations = AsyncMock(return_value=[_custom_api_record()])

    response = TestClient(app).get("/api/v1/integrations")

    assert response.status_code == 200
    custom = response.json()["integrations"][0]
    assert custom["kind"] == "custom_api"
    assert custom["credential_mode"] == "tenant_api"
    assert custom["base_url"] == "https://api.example.com"
    assert custom["field_status"] == [{"id": "api_key", "configured": True, "last_four": "cret", "source": "tenant"}]
    assert custom["tool_bindings"] == [
        {"tool_name": "api_orders_get_order", "agent_name": "MainAgent", "capability": None}
    ]
    assert custom["operation_count"] == 1


def test_create_custom_api_keeps_secret_out_of_response_and_materializes_assignments(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    custom_service = get_custom_api_integration_service()
    monkeypatch.setattr(custom_service, "create_integration", AsyncMock(return_value=_custom_api_record()))
    monkeypatch.setattr(integrations.tool_registry, "invalidate_tenant_state", MagicMock())
    monkeypatch.setattr(integrations, "invalidate_agent_runtime_cache", AsyncMock())

    response = TestClient(app).post(
        "/api/v1/integrations",
        json={
            "slug": "orders",
            "display_name": "Orders API",
            "description": "Read tenant orders",
            "base_url": "https://api.example.com",
            "auth_type": "api_key",
            "auth_header_name": "X-Workspace-Key",
            "api_key": "top-secret",
            "operations": [
                {
                    "key": "get_order",
                    "description": "Get an order",
                    "method": "GET",
                    "path": "/orders/{order_id}",
                    "parameters": [
                        {
                            "name": "order_id",
                            "location": "path",
                            "required": True,
                            "schema": {"type": "string"},
                        }
                    ],
                }
            ],
            "agent_ids": ["MainAgent"],
        },
    )

    assert response.status_code == 201
    assert "top-secret" not in response.text
    call = custom_service.create_integration.await_args.kwargs
    assert call["api_key"] == "top-secret"
    assert call["agent_ids"] == ["MainAgent"]
    assert call["operations"][0]["parameters"][0]["schema"] == {"type": "string"}


def test_create_custom_api_requires_header_for_api_key_auth(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal

    response = TestClient(app).post(
        "/api/v1/integrations",
        json={
            "slug": "orders",
            "display_name": "Orders API",
            "description": "Read tenant orders",
            "base_url": "https://api.example.com",
            "auth_type": "api_key",
            "api_key": "top-secret",
            "operations": [],
            "agent_ids": [],
        },
    )

    assert response.status_code == 400
    assert "top-secret" not in response.text
    assert _error_message(response, "integration_definition_invalid") == "auth.header_name must be a string"


def test_list_integrations_reports_a_key_split_across_sources_as_unconfigured(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    service.list_integration_status = AsyncMock(
        return_value=_all_statuses(
            {
                "reddit": _status_for(
                    "reddit",
                    tenant_fields={"client_id": "c-id"},
                    platform_fields={"client_secret"},
                    status=INTEGRATION_STATUS_CONFIGURED,
                    is_active=True,
                )
            }
        )
    )
    _install_key_store(monkeypatch, service)

    response = client.get("/api/v1/integrations")

    assert response.status_code == 200
    reddit = {item["id"]: item for item in response.json()["integrations"]}["reddit"]
    assert reddit["configured"] is False
    assert reddit["source"] == "none"
    assert reddit["field_status"] == [
        {"id": "client_id", "configured": True, "last_four": "c-id", "source": "tenant"},
        {"id": "client_secret", "configured": False, "last_four": None, "source": "platform"},
        {"id": "user_agent", "configured": False, "last_four": None, "source": "none"},
    ]


def test_list_integrations_reports_platform_source_with_optional_default(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    service.list_integration_status = AsyncMock(
        return_value=_all_statuses(
            {
                "reddit": _status_for(
                    "reddit",
                    platform_fields={"client_id", "client_secret"},
                    status=INTEGRATION_STATUS_CONFIGURED,
                    is_active=True,
                )
            }
        )
    )
    _install_key_store(monkeypatch, service)

    response = client.get("/api/v1/integrations")

    assert response.status_code == 200
    reddit = {item["id"]: item for item in response.json()["integrations"]}["reddit"]
    assert reddit["configured"] is True
    assert reddit["source"] == "platform"
    assert reddit["field_status"] == [
        {"id": "client_id", "configured": False, "last_four": None, "source": "platform"},
        {"id": "client_secret", "configured": False, "last_four": None, "source": "platform"},
        {"id": "user_agent", "configured": False, "last_four": None, "source": "none"},
    ]


def test_get_integration_returns_single(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    service.list_integration_status = AsyncMock(return_value=_all_statuses())
    _install_key_store(monkeypatch, service)

    response = client.get("/api/v1/integrations/perplexity")

    assert response.status_code == 200
    assert response.json()["id"] == "perplexity"
    assert response.json()["docs_url"] == "https://docs.perplexity.ai/docs/getting-started/overview"
    assert [field["id"] for field in response.json()["fields"]] == ["api_key"]
    assert response.json()["credential_mode"] == "external_api_key"


def test_get_native_integration_returns_managed_manifest_metadata(monkeypatch, _stub_native_integration_service):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    service.list_integration_status = AsyncMock(return_value=_all_statuses())
    _install_key_store(monkeypatch, service)

    response = client.get(f"/api/v1/integrations/{_NATIVE_PROVIDER_ID}")

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == _NATIVE_PROVIDER_ID
    assert body["credential_mode"] == "managed_key_pair"
    assert body["fields"] == []
    assert body["availability"]["state"] == "not_configured"
    assert body["provisioning"]["state"] == "not_installed"
    assert body["tool_bindings"][0] == {
        "tool_name": _NATIVE_TOOL_NAME,
        "agent_name": _NATIVE_AGENT_NAME,
        "capability": "schema_discovery",
    }
    _stub_native_integration_service.get_state.assert_awaited_once_with(_NATIVE_PROVIDER_ID, "tenant-a")


def test_get_slack_integration_returns_managed_oauth_metadata(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    service.list_integration_status = AsyncMock(return_value=_all_statuses())
    _install_key_store(monkeypatch, service)

    response = client.get("/api/v1/integrations/slack_agent")

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == "slack_agent"
    assert body["auth_scheme"] == "oauth_authorization_code"
    assert body["credential_mode"] == "managed_oauth_installation"
    assert body["fields"] == []
    assert body["availability"] == {
        "configured": False,
        "state": "not_configured",
        "source": "none",
        "message": "Slack app credentials are not configured.",
    }
    assert body["provisioning"] is None
    assert body["agent_bindings"] == [
        {
            "agent_name": "SlackAgent",
            "binding_type": "sub_agent",
            "parent_agent_name": None,
        }
    ]


def test_get_integration_unknown_id_returns_404(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    _install_key_store(monkeypatch, service)

    response = client.get("/api/v1/integrations/not_an_integration")

    assert response.status_code == 404
    service.list_integration_status.assert_not_called()


# ---------------------------------------------------------------------------
# PUT save
# ---------------------------------------------------------------------------


def test_save_single_field_integration(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    service.save_integration_credentials = AsyncMock()
    service.list_integration_status = AsyncMock(
        return_value=_all_statuses(
            {
                "perplexity": _status_for(
                    "perplexity",
                    tenant_fields={"api_key": "key1"},
                    status=INTEGRATION_STATUS_CONFIGURED,
                    is_active=True,
                )
            }
        )
    )
    _install_key_store(monkeypatch, service)

    response = client.put("/api/v1/integrations/perplexity", json={"credentials": {"api_key": "tenant-pplx"}})

    assert response.status_code == 200
    assert response.json()["configured"] is True
    assert response.json()["source"] == "tenant"
    service.save_integration_credentials.assert_awaited_once_with(
        provider_id="perplexity",
        fields={"api_key": "tenant-pplx"},
        saved_by=canonical_test_user_id("auth0|user_123"),
        audit_principal=ANY,
    )
    assert service.save_integration_credentials.await_args.kwargs["audit_principal"].user_id == canonical_test_user_id(
        "auth0|user_123"
    )


def test_save_reddit_requires_secret_but_not_user_agent(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    _install_key_store(monkeypatch, service)

    response = client.put(
        "/api/v1/integrations/reddit",
        json={"credentials": {"client_id": "rc-id"}},
    )

    assert response.status_code == 400
    detail = response.json()["detail"]
    # client_secret is required and missing; user_agent is optional (the tool
    # supplies a runtime default) so it must NOT be flagged as missing.
    assert "client_secret" in detail
    assert "user_agent" not in detail
    service.save_integration_credentials.assert_not_called()


def test_save_reddit_without_user_agent_succeeds(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    service.save_integration_credentials = AsyncMock()
    service.list_integration_status = AsyncMock(
        return_value=_all_statuses(
            {
                "reddit": _status_for(
                    "reddit",
                    tenant_fields={"client_id": "1234", "client_secret": "5678"},
                    status=INTEGRATION_STATUS_CONFIGURED,
                    is_active=True,
                )
            }
        )
    )
    _install_key_store(monkeypatch, service)

    response = client.put(
        "/api/v1/integrations/reddit",
        json={"credentials": {"client_id": "rc-id", "client_secret": "rc-secret"}},
    )

    assert response.status_code == 200
    assert response.json()["configured"] is True
    assert response.json()["source"] == "tenant"
    service.save_integration_credentials.assert_awaited_once_with(
        provider_id="reddit",
        fields={"client_id": "rc-id", "client_secret": "rc-secret"},
        saved_by=canonical_test_user_id("auth0|user_123"),
        audit_principal=ANY,
    )


def test_save_reddit_rejects_blank_user_agent(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    _install_key_store(monkeypatch, service)

    response = client.put(
        "/api/v1/integrations/reddit",
        json={"credentials": {"client_id": "rc-id", "client_secret": "rc-secret", "user_agent": "   "}},
    )

    assert response.status_code == 400
    assert "user_agent" in response.json()["detail"]
    service.save_integration_credentials.assert_not_called()


def test_save_reddit_with_all_fields(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    service.save_integration_credentials = AsyncMock()
    service.list_integration_status = AsyncMock(
        return_value=_all_statuses(
            {
                "reddit": _status_for(
                    "reddit",
                    tenant_fields={"client_id": "1234", "client_secret": "5678", "user_agent": "gent"},
                    status=INTEGRATION_STATUS_CONFIGURED,
                    is_active=True,
                )
            }
        )
    )
    _install_key_store(monkeypatch, service)

    response = client.put(
        "/api/v1/integrations/reddit",
        json={
            "credentials": {
                "client_id": "rc-id",
                "client_secret": "rc-secret",
                "user_agent": "rc-agent",
            }
        },
    )

    assert response.status_code == 200
    assert response.json()["configured"] is True
    service.save_integration_credentials.assert_awaited_once_with(
        provider_id="reddit",
        fields={"client_id": "rc-id", "client_secret": "rc-secret", "user_agent": "rc-agent"},
        saved_by=canonical_test_user_id("auth0|user_123"),
        audit_principal=ANY,
    )


def test_save_rejects_unknown_field(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    _install_key_store(monkeypatch, service)

    response = client.put(
        "/api/v1/integrations/perplexity",
        json={"credentials": {"api_key": "v", "bogus": "x"}},
    )

    assert response.status_code == 400
    assert "bogus" in response.json()["detail"]
    service.save_integration_credentials.assert_not_called()


def test_save_rejects_empty_value(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    _install_key_store(monkeypatch, service)

    response = client.put("/api/v1/integrations/perplexity", json={"credentials": {"api_key": "   "}})

    assert response.status_code == 400
    service.save_integration_credentials.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [
        [{"api_key": "plaintext-secret"}],
        ["api_key=plaintext-secret"],
        "api_key=plaintext-secret",
        123,
        True,
        None,
    ],
)
def test_save_rejects_top_level_non_object_json_without_echoing_secret(monkeypatch, body):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    _install_key_store(monkeypatch, service)

    response = client.put(
        "/api/v1/integrations/perplexity",
        content=json.dumps(body),
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 400
    assert _error_message(response, "integration_request_invalid") == "Request body must be a JSON object."
    assert "plaintext-secret" not in response.text
    service.save_integration_credentials.assert_not_called()


def test_save_rejects_non_object_credentials_without_echoing_secret(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    _install_key_store(monkeypatch, service)

    response = client.put(
        "/api/v1/integrations/perplexity",
        json={"credentials": "api_key=plaintext-secret"},
    )

    assert response.status_code == 400
    assert (
        _error_message(response, "integration_credentials_invalid")
        == "credentials must be an object mapping field ids to string values."
    )
    assert "plaintext-secret" not in response.text
    service.save_integration_credentials.assert_not_called()


def test_save_rejects_non_string_credential_without_echoing_secret(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    _install_key_store(monkeypatch, service)

    response = client.put(
        "/api/v1/integrations/perplexity",
        json={"credentials": {"api_key": {"secret": "plaintext-secret"}}},
    )

    assert response.status_code == 400
    assert _error_message(response, "integration_credentials_invalid") == "Credential field 'api_key' must be a string."
    assert "plaintext-secret" not in response.text
    service.save_integration_credentials.assert_not_called()


def test_save_rejects_unknown_top_level_field_without_echoing_secret(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    _install_key_store(monkeypatch, service)

    response = client.put(
        "/api/v1/integrations/perplexity",
        json={"credentials": {"api_key": "tenant-pplx"}, "api_key": "plaintext-secret"},
    )

    assert response.status_code == 400
    assert _error_message(response, "integration_request_invalid") == "Unsupported request field(s): api_key"
    assert "plaintext-secret" not in response.text
    service.save_integration_credentials.assert_not_called()


def test_save_redacts_service_error(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    service.save_integration_credentials = AsyncMock(
        side_effect=ValueError("provider rejected api_key=plaintext-secret")
    )
    _install_key_store(monkeypatch, service)

    response = client.put("/api/v1/integrations/perplexity", json={"credentials": {"api_key": "tenant-pplx"}})

    assert response.status_code == 400
    assert _error_message(response, "integration_credentials_invalid") == "provider rejected api_key=[REDACTED]"
    assert "plaintext-secret" not in response.text


def test_save_unknown_integration_returns_404(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    _install_key_store(monkeypatch, service)

    response = client.put("/api/v1/integrations/not_an_integration", json={"credentials": {"api_key": "v"}})

    assert response.status_code == 404
    service.save_integration_credentials.assert_not_called()


def test_save_native_integration_rejects_external_key_storage(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    _install_key_store(monkeypatch, service)

    response = client.put(f"/api/v1/integrations/{_NATIVE_PROVIDER_ID}", json={"credentials": {}})

    assert response.status_code == 400
    assert _error_message(response, "integration_credential_update_unsupported") == (
        f"Integration '{_NATIVE_PROVIDER_ID}' does not support credential updates through this endpoint."
    )
    service.save_integration_credentials.assert_not_called()


# ---------------------------------------------------------------------------
# POST test (v1 stub)
# ---------------------------------------------------------------------------


def test_test_integration_ok_when_probe_succeeds(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    service.set_integration_probe_result = AsyncMock(return_value=True)
    _install_key_store(monkeypatch, service)
    resolver = _resolver_with(return_value=_resolved_api_key("resolved-key"))
    monkeypatch.setattr(integrations, "resolve_workspace_api_key", resolver)
    probe = AsyncMock(return_value=ProbeResult(ok=True, error=None))
    monkeypatch.setattr(integrations, "run_integration_probe", probe)

    response = client.post("/api/v1/integrations/perplexity/test")

    assert response.status_code == 200
    assert response.json() == {"ok": True, "error": None}
    # The probe is given the resolved plaintext credential set keyed by field id.
    probe.assert_awaited_once_with("perplexity", {"api_key": "resolved-key"})
    assert resolver.await_args.kwargs == {"provider_id": "perplexity"}
    service.set_integration_probe_result.assert_awaited_once()
    kwargs = service.set_integration_probe_result.await_args.kwargs
    assert kwargs == {"provider_id": "perplexity", "error": None}


def test_test_integration_probes_unsaved_credentials_without_persisting(monkeypatch):
    """Fails when unsaved values are stored, not used, logged, echoed, or when an omitted field is not resolved."""
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    _install_key_store(monkeypatch, service)
    resolver = _resolver_with(
        return_value=_resolved_api_key(
            None, provider_id="alpaca", fields={"api_key_id": "saved-key-id", "secret_key": "saved-secret-value"}
        )
    )
    monkeypatch.setattr(integrations, "resolve_workspace_api_key", resolver)
    requests: list = []

    def handle(request):
        requests.append(request)
        return probes.httpx.Response(200, json={"status": "ACTIVE"})

    monkeypatch.setattr(
        probes, "new_probe_client", lambda: probes.httpx.AsyncClient(transport=probes.httpx.MockTransport(handle))
    )
    logged: list[str] = []
    monkeypatch.setattr(integrations.logger, "warning", lambda message, **kwargs: logged.append(f"{message} {kwargs}"))

    response = client.post(
        "/api/v1/integrations/alpaca/test", json={"credentials": {"secret_key": "unsaved-secret-value"}}
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True, "error": None}
    assert [(request.headers["APCA-API-KEY-ID"], request.headers["APCA-API-SECRET-KEY"]) for request in requests] == [
        ("saved-key-id", "unsaved-secret-value")
    ]
    assert resolver.await_args.kwargs == {"provider_id": "alpaca"}
    service.set_integration_probe_result.assert_not_called()
    service.save_integration_credentials.assert_not_called()
    assert "unsaved-secret-value" not in " ".join(logged)


@pytest.mark.parametrize(
    ("integration_id", "credentials", "detail"),
    [
        (
            "alpaca",
            {"secret": "unsaved-secret-value"},
            "Integration 'alpaca' has no field(s) ['secret']. Allowed fields: api_key_id, secret_key",
        ),
        ("alpaca", {"secret_key": "   "}, "Integration 'alpaca' received empty value(s) for: secret_key"),
        (
            _NATIVE_PROVIDER_ID,
            {"api_key": "unsaved-secret-value"},
            f"Integration '{_NATIVE_PROVIDER_ID}' tests its saved connection only and does not accept credentials.",
        ),
    ],
)
def test_test_integration_rejects_unsaved_credentials_it_cannot_use(monkeypatch, integration_id, credentials, detail):
    """Fails when an unknown or empty field, or credentials for a managed integration, reach a probe or echo back."""
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)
    probe = AsyncMock()
    monkeypatch.setattr(integrations, "run_integration_probe", probe)

    response = client.post(f"/api/v1/integrations/{integration_id}/test", json={"credentials": credentials})

    assert response.status_code == 422
    assert (
        _error_message(
            response,
            (
                "integration_saved_connection_required"
                if integration_id == _NATIVE_PROVIDER_ID
                else "integration_credentials_invalid"
            ),
        )
        == detail
    )
    assert "unsaved-secret-value" not in response.text
    probe.assert_not_called()


def test_test_integration_error_when_probe_rejects_credentials(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    service.set_integration_probe_result = AsyncMock(return_value=True)
    _install_key_store(monkeypatch, service)
    resolver = _resolver_with(return_value=_resolved_api_key("resolved-key", source="platform"))
    monkeypatch.setattr(integrations, "resolve_workspace_api_key", resolver)
    probe = AsyncMock(return_value=ProbeResult(ok=False, error="Authentication failed (invalid credentials)"))
    monkeypatch.setattr(integrations, "run_integration_probe", probe)

    response = client.post("/api/v1/integrations/perplexity/test")

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert body["error"] == "Authentication failed (invalid credentials)"
    kwargs = service.set_integration_probe_result.await_args.kwargs
    assert kwargs == {"provider_id": "perplexity", "error": "Authentication failed (invalid credentials)"}


def test_test_integration_does_not_probe_when_required_credential_missing(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    service.set_integration_probe_result = AsyncMock(return_value=True)
    _install_key_store(monkeypatch, service)
    resolver = _resolver_with(return_value=_resolved_api_key(None))
    monkeypatch.setattr(integrations, "resolve_workspace_api_key", resolver)
    probe = AsyncMock(return_value=ProbeResult(ok=True, error=None))
    monkeypatch.setattr(integrations, "run_integration_probe", probe)

    response = client.post("/api/v1/integrations/perplexity/test")

    assert response.status_code == 200
    assert response.json()["ok"] is False
    # A required field that does not resolve must short-circuit before the probe.
    probe.assert_not_awaited()


def test_test_integration_error_when_credential_missing(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    service.set_integration_probe_result = AsyncMock(return_value=True)
    _install_key_store(monkeypatch, service)
    resolver = _resolver_with(return_value=_resolved_api_key(None))
    monkeypatch.setattr(integrations, "resolve_workspace_api_key", resolver)

    response = client.post("/api/v1/integrations/perplexity/test")

    assert response.status_code == 200
    assert response.json()["ok"] is False
    assert "api_key" in response.json()["error"]
    kwargs = service.set_integration_probe_result.await_args.kwargs
    assert kwargs == {"provider_id": "perplexity", "error": "No credential resolves for field(s): api_key"}


def test_test_reddit_ok_when_user_agent_unresolved(monkeypatch):
    """Optional user_agent missing must not fail the probe (spec supplies a default)."""
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    service.set_integration_probe_result = AsyncMock(return_value=True)
    _install_key_store(monkeypatch, service)

    resolver = _resolver_with(
        return_value=_resolved_api_key(
            None, provider_id="reddit", fields={"client_id": "resolved", "client_secret": "resolved"}
        )
    )
    monkeypatch.setattr(integrations, "resolve_workspace_api_key", resolver)
    probe = AsyncMock(return_value=ProbeResult(ok=True, error=None))
    monkeypatch.setattr(integrations, "run_integration_probe", probe)

    response = client.post("/api/v1/integrations/reddit/test")

    assert response.status_code == 200
    assert response.json() == {"ok": True, "error": None}
    assert resolver.await_args.kwargs == {"provider_id": "reddit"}
    # The unresolved optional user_agent is supplied from the spec default so the
    # probe still receives all three reddit fields.
    reddit_user_agent_default = INTEGRATION_SPECS["reddit"].field("user_agent").default
    assert reddit_user_agent_default is not None
    probe.assert_awaited_once_with(
        "reddit",
        {
            "client_id": "resolved",
            "client_secret": "resolved",
            "user_agent": reddit_user_agent_default,
        },
    )
    kwargs = service.set_integration_probe_result.await_args.kwargs
    assert kwargs == {"provider_id": "reddit", "error": None}


def test_test_integration_logs_when_probe_not_persisted(monkeypatch):
    """ok=True but no tenant row to persist on (platform-only) is logged, not silent."""
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    # No active tenant integration row -> probe result not recorded.
    service.set_integration_probe_result = AsyncMock(return_value=False)
    _install_key_store(monkeypatch, service)
    resolver = _resolver_with(return_value=_resolved_api_key("resolved-key", source="platform"))
    monkeypatch.setattr(integrations, "resolve_workspace_api_key", resolver)
    monkeypatch.setattr(integrations, "run_integration_probe", AsyncMock(return_value=ProbeResult(ok=True, error=None)))

    # EnhancedLogger does not propagate to stdlib caplog; assert the call directly.
    warning_mock = MagicMock()
    monkeypatch.setattr(integrations.logger, "warning", warning_mock)

    response = client.post("/api/v1/integrations/perplexity/test")

    assert response.status_code == 200
    assert response.json() == {"ok": True, "error": None}
    warning_mock.assert_called_once()
    message = warning_mock.call_args.args[0]
    assert "probe result not persisted" in message
    assert warning_mock.call_args.kwargs["event"] == "integration.test.probe_not_persisted"


def test_test_integration_probe_drift_fails_closed(monkeypatch):
    """A probe that raises (registry/field drift) must fail closed with ok=False
    and a sanitized error, not surface as a raw 500."""
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    service.set_integration_probe_result = AsyncMock(return_value=True)
    _install_key_store(monkeypatch, service)
    resolver = _resolver_with(return_value=_resolved_api_key("resolved-key"))
    monkeypatch.setattr(integrations, "resolve_workspace_api_key", resolver)
    # Simulate a probe that reads a field the spec did not supply.
    probe = AsyncMock(side_effect=KeyError("api_key"))
    monkeypatch.setattr(integrations, "run_integration_probe", probe)

    response = client.post("/api/v1/integrations/perplexity/test")

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert body["error"] is not None
    assert body["error"] == "Integration probe could not run due to an internal configuration error."
    # The probe result is still persisted as an error state.
    kwargs = service.set_integration_probe_result.await_args.kwargs
    assert kwargs == {
        "provider_id": "perplexity",
        "error": "Integration probe could not run due to an internal configuration error.",
    }


def test_test_integration_probe_drift_does_not_echo_exception_value(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    service.set_integration_probe_result = AsyncMock(return_value=True)
    _install_key_store(monkeypatch, service)
    resolver = _resolver_with(return_value=_resolved_api_key("resolved-key"))
    monkeypatch.setattr(integrations, "resolve_workspace_api_key", resolver)
    monkeypatch.setattr(
        integrations, "run_integration_probe", AsyncMock(side_effect=ValueError("api_key=plaintext-secret"))
    )

    response = client.post("/api/v1/integrations/perplexity/test")

    assert response.status_code == 200
    assert response.json() == {
        "ok": False,
        "error": "Integration probe could not run due to an internal configuration error.",
    }
    assert "plaintext-secret" not in response.text


def test_test_integration_unreadable_stored_key_fails_closed_without_echoing_it(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    service.set_integration_probe_result = AsyncMock(return_value=True)
    _install_key_store(monkeypatch, service)
    secret = "plaintext-secret"
    resolver = _resolver_with(side_effect=ConnectionSecretDecryptionError(f"tenant decrypt failed api_key={secret}"))
    monkeypatch.setattr(integrations, "resolve_workspace_api_key", resolver)
    probe = AsyncMock(return_value=ProbeResult(ok=True, error=None))
    monkeypatch.setattr(integrations, "run_integration_probe", probe)

    response = client.post("/api/v1/integrations/perplexity/test")

    assert response.status_code == 200
    body = response.json()
    assert body == {"ok": False, "error": "The stored key could not be read; enter it again."}
    assert secret not in response.text
    probe.assert_not_awaited()
    kwargs = service.set_integration_probe_result.await_args.kwargs
    assert kwargs == {"provider_id": "perplexity", "error": "The stored key could not be read; enter it again."}


def test_test_integration_unknown_id_returns_404(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    _install_key_store(monkeypatch, service)

    response = client.post("/api/v1/integrations/not_an_integration/test")

    assert response.status_code == 404
    service.set_integration_probe_result.assert_not_called()


def test_test_native_integration_uses_native_connection_probe(monkeypatch, _stub_native_integration_service):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    _install_key_store(monkeypatch, service)
    resolver = _resolver_with(return_value=_resolved_api_key("should-not-resolve"))
    monkeypatch.setattr(integrations, "resolve_workspace_api_key", resolver)
    _stub_native_integration_service.test_connection = AsyncMock(
        return_value=NativeIntegrationTestResult(ok=True, error=None)
    )

    response = client.post(f"/api/v1/integrations/{_NATIVE_PROVIDER_ID}/test")

    assert response.status_code == 200
    assert response.json() == {"ok": True, "error": None}
    _stub_native_integration_service.test_connection.assert_awaited_once_with(_NATIVE_PROVIDER_ID, "tenant-a")
    resolver.assert_not_called()
    service.set_integration_probe_result.assert_not_called()


def test_test_native_integration_reports_missing_managed_secret(monkeypatch, _stub_native_integration_service):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    _stub_native_integration_service.test_connection = AsyncMock(
        return_value=NativeIntegrationTestResult(
            ok=False,
            error=_NATIVE_AVAILABILITY_MESSAGE,
        )
    )

    response = client.post(f"/api/v1/integrations/{_NATIVE_PROVIDER_ID}/test")

    assert response.status_code == 200
    assert response.json() == {
        "ok": False,
        "error": _NATIVE_AVAILABILITY_MESSAGE,
    }


def test_test_slack_uses_first_enabled_workspace_installation(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    async def slack_available(
        integration_id: str,
        *,
        tenant_id: str | None = None,
    ) -> IntegrationAvailability:
        assert integration_id == "slack_agent"
        assert tenant_id == "tenant-a"
        return IntegrationAvailability(
            integration_id="slack_agent",
            configured=True,
            source="tenant",
            status=INTEGRATION_STATUS_CONFIGURED,
        )

    slack_service = AsyncMock()
    slack_service.list_installations = AsyncMock(return_value=[MagicMock(slack_team_id="T123")])
    slack_service.test_installation_connection = AsyncMock(return_value=MagicMock(ok=True, error=None))
    monkeypatch.setattr(integrations, "get_integration_availability", slack_available)
    monkeypatch.setattr(
        "agentflow_core.slack.slack_integration_service.get_slack_integration_service",
        lambda: slack_service,
    )
    monkeypatch.setattr(
        "agentflow_core.app.endpoints.integrations.get_slack_integration_service",
        lambda: slack_service,
    )

    response = client.post("/api/v1/integrations/slack_agent/test")

    assert response.status_code == 200
    assert response.json() == {"ok": True, "error": None}
    slack_service.list_installations.assert_awaited_once_with(tenant_id="tenant-a", include_disabled=False)
    slack_service.test_installation_connection.assert_awaited_once_with(tenant_id="tenant-a", slack_team_id="T123")


def test_test_slack_shared_connection_uses_shared_read_action(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    async def slack_available(
        integration_id: str,
        *,
        tenant_id: str | None = None,
    ) -> IntegrationAvailability:
        assert integration_id == "slack_agent"
        assert tenant_id == "tenant-a"
        return IntegrationAvailability(
            integration_id="slack_agent",
            configured=True,
            source="shared",
            status=INTEGRATION_STATUS_CONFIGURED,
        )

    shared_action = AsyncMock(return_value={"slackConversations": []})
    slack_service = AsyncMock()
    slack_service.list_installations = AsyncMock(return_value=[])
    monkeypatch.setattr(integrations, "get_integration_availability", slack_available)
    monkeypatch.setattr(integrations, "execute_shared_integration_action", shared_action, raising=False)
    monkeypatch.setattr(
        "agentflow_core.slack.slack_integration_service.get_slack_integration_service",
        lambda: slack_service,
    )
    monkeypatch.setattr(
        "agentflow_core.app.endpoints.integrations.get_slack_integration_service",
        lambda: slack_service,
    )

    response = client.post(
        "/api/v1/integrations/slack_agent/test",
        headers={"Authorization": "Bearer user-token"},
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True, "error": None}
    shared_action.assert_awaited_once_with(
        provider_id="slack",
        capability="channels_read",
        action="slack.conversations.list",
        payload={},
        tool_name="test_slack_connection",
    )
    slack_service.list_installations.assert_not_awaited()


@pytest.mark.parametrize("mode", ["legacy_slack", "declared_managed", "undeclared_managed"])
def test_test_managed_oauth_uses_only_declared_requester_probe(monkeypatch, mode):
    """Test dispatch must use the current requester, not another user's or a bot's credentials."""
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)
    observed: list[tuple[str, str | None, str | None, dict[str, str]]] = []

    async def requester_probe(credentials: dict[str, str]) -> ProbeResult:
        principal = get_auth_principal()
        assert principal is not None
        observed.append((principal.user_id, get_tenant_id(), get_bearer_token(), credentials))
        # Only this exact requester owns a connected account. The provider callback
        # reads request context through the existing probe registry, not a fake key.
        if principal.user_id == canonical_test_user_id("auth0|user_123"):
            return ProbeResult(ok=True)
        return ProbeResult(ok=False, error="OAuth unavailable: access_token=owner-secret")

    monkeypatch.setattr(probes, "INTEGRATION_PROBES", dict(probes.INTEGRATION_PROBES))
    probes.register_integration_probe("requester_managed_probe", requester_probe)
    provider = "slack_agent" if mode == "legacy_slack" else "requester_managed"
    if mode != "legacy_slack":
        monkeypatch.setitem(
            INTEGRATION_MANIFESTS,
            provider,
            IntegrationManifest(
                provider_id=provider,
                display_name="Requester managed account",
                category="productivity",
                description="A per-requester managed OAuth connection.",
                auth_scheme="oauth_authorization_code",
                fields=(),
                docs_url="https://example.com/managed-account",
                probe=IntegrationProbeBinding(probe_id="requester_managed_probe")
                if mode == "declared_managed"
                else None,
                capabilities=("read_account",),
                credential_mode="managed_oauth_installation",
            ),
        )
    resolver = AsyncMock(side_effect=AssertionError("Managed probes must resolve their own requester credentials"))
    monkeypatch.setattr(integrations, "resolve_workspace_api_key", resolver)
    service = AsyncMock()
    _install_key_store(monkeypatch, service)

    response = client.post(f"/api/v1/integrations/{provider}/test", headers={"Authorization": "Bearer first-token"})
    if mode == "legacy_slack":
        assert response.status_code == 200
        assert response.json() == {"ok": False, "error": "Slack app credentials are not configured."}
    elif mode == "undeclared_managed":
        assert response.status_code == 400
        assert _error_message(response, "integration_test_unsupported") == (
            "Managed OAuth integration 'requester_managed' does not support connection tests."
        )
    else:
        assert response.status_code == 200
        assert response.json() == {"ok": True, "error": None}

        async def second_requester() -> AuthenticatedPrincipal:
            return authenticated_principal_fixture(
                user_id=canonical_test_user_id("auth0|user_456"),
                tenant_name="tenant-a",
                principal_type="user",
                token_scopes=["agentflow:admin"],
            )

        app.dependency_overrides[integrations.get_current_principal] = second_requester
        second = client.post(f"/api/v1/integrations/{provider}/test", headers={"Authorization": "Bearer second-token"})
        assert second.status_code == 200
        assert second.json() == {"ok": False, "error": "OAuth unavailable: access_token=[REDACTED]"}
        assert observed == [
            (canonical_test_user_id("auth0|user_123"), "tenant-a", "first-token", {}),
            (canonical_test_user_id("auth0|user_456"), "tenant-a", "second-token", {}),
        ]
        app.dependency_overrides[integrations.get_current_principal] = _non_admin_user_principal
        denied = client.post(f"/api/v1/integrations/{provider}/test")
        assert denied.status_code == 403
        assert (denied.json()["code"], denied.json()["message"]) == (
            "permission_denied",
            "This endpoint requires a tenant admin principal.",
        )
        assert len(observed) == 2
    if mode != "declared_managed":
        assert observed == []
    resolver.assert_not_called()
    # A personal connection result must not become tenant-wide probe state.
    service.set_integration_probe_result.assert_not_called()


# ---------------------------------------------------------------------------
# POST install
# ---------------------------------------------------------------------------


def test_install_native_integration_converges_catalog_bindings(monkeypatch, _stub_native_integration_service):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    service.list_integration_status = AsyncMock(return_value=_all_statuses())
    _install_key_store(monkeypatch, service)
    invalidate_registry = AsyncMock()
    monkeypatch.setattr(integrations.tool_registry, "invalidate_tenant_state", MagicMock())
    monkeypatch.setattr(integrations, "get_agent_registry", lambda: MagicMock(invalidate_cache=invalidate_registry))

    response = client.post(f"/api/v1/integrations/{_NATIVE_PROVIDER_ID}/install")

    assert response.status_code == 200
    body = response.json()
    assert body["integration"]["id"] == _NATIVE_PROVIDER_ID
    assert body["integration"]["configured"] is True
    assert body["integration"]["source"] == "managed_secret"
    assert body["integration"]["provisioning"]["state"] == "enabled"
    assert body["message"] == (
        f"Integration '{_NATIVE_PROVIDER_NAME}' installed 2 new catalog bindings with state 'enabled'."
    )
    assert body["provisioned_tool_names"] == [_NATIVE_TOOL_NAME]
    assert body["provisioned_agent_names"] == [_NATIVE_AGENT_NAME]
    _stub_native_integration_service.install.assert_awaited_once_with(
        _NATIVE_PROVIDER_ID, "tenant-a", audit_principal=ANY
    )
    principal = _stub_native_integration_service.install.await_args.kwargs["audit_principal"]
    assert principal.user_id == canonical_test_user_id("auth0|user_123")
    assert principal.tenant_name == "tenant-a"
    integrations.tool_registry.invalidate_tenant_state.assert_called_once()
    invalidate_registry.assert_awaited_once()


def test_hidden_native_binding_is_filtered_and_blocks_opaque_install_before_provisioning(
    monkeypatch,
    _stub_native_integration_service,
):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)
    service = AsyncMock()
    service.list_integration_status = AsyncMock(return_value=_all_statuses())
    _install_key_store(monkeypatch, service)
    snapshot = extension_contribution_registry.snapshot()
    try:
        register_catalog_exposure_policy("test.catalog", hidden_tools={_NATIVE_TOOL_NAME})

        detail = client.get(f"/api/v1/integrations/{_NATIVE_PROVIDER_ID}")
        install = client.post(f"/api/v1/integrations/{_NATIVE_PROVIDER_ID}/install")
    finally:
        extension_contribution_registry.restore(snapshot)

    assert detail.status_code == 200
    assert [binding["tool_name"] for binding in detail.json()["tool_bindings"]] == [_SECOND_NATIVE_TOOL_NAME]
    assert detail.json()["provisioning"]["enabled_tool_names"] == []
    assert install.status_code == 409
    _stub_native_integration_service.install.assert_not_awaited()


def test_install_native_integration_reports_already_installed_when_no_bindings_changed(
    monkeypatch,
    _stub_native_integration_service,
):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    _stub_native_integration_service.install = AsyncMock(
        return_value=NativeIntegrationInstallResult(
            provider_id=_NATIVE_PROVIDER_ID,
            state=_native_state(configured=True, provisioning_state="enabled", installed=True, enabled=True),
            provisioned_tool_names=(),
            provisioned_agent_names=(),
        )
    )
    service = AsyncMock()
    service.list_integration_status = AsyncMock(return_value=_all_statuses())
    _install_key_store(monkeypatch, service)
    invalidate_registry = AsyncMock()
    monkeypatch.setattr(integrations.tool_registry, "invalidate_tenant_state", MagicMock())
    monkeypatch.setattr(integrations, "get_agent_registry", lambda: MagicMock(invalidate_cache=invalidate_registry))

    response = client.post(f"/api/v1/integrations/{_NATIVE_PROVIDER_ID}/install")

    assert response.status_code == 200
    body = response.json()
    assert body["message"] == f"Integration '{_NATIVE_PROVIDER_NAME}' is already installed with state 'enabled'."
    assert body["provisioned_tool_names"] == []
    assert body["provisioned_agent_names"] == []


def test_install_native_integration_unexpected_failure_returns_safe_500(
    monkeypatch,
    _stub_native_integration_service,
):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)
    secret = "plaintext-secret"

    _stub_native_integration_service.install = AsyncMock(side_effect=RuntimeError(f"failed api_key={secret}"))
    invalidate_registry = AsyncMock()
    monkeypatch.setattr(integrations.tool_registry, "invalidate_tenant_state", MagicMock())
    monkeypatch.setattr(integrations, "get_agent_registry", lambda: MagicMock(invalidate_cache=invalidate_registry))

    response = client.post(f"/api/v1/integrations/{_NATIVE_PROVIDER_ID}/install")

    assert response.status_code == 500
    assert _error_message(response, "native_install_unconfirmed") == (
        "Installation could not be confirmed. Refresh integration status before starting another install."
    )
    assert secret not in response.text
    integrations.tool_registry.invalidate_tenant_state.assert_called_once()
    invalidate_registry.assert_awaited_once()


def test_install_native_integration_failure_keeps_safe_response_when_cache_invalidation_fails(
    monkeypatch,
    _stub_native_integration_service,
):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    _stub_native_integration_service.install = AsyncMock(side_effect=RuntimeError("install failed"))
    invalidate_registry = AsyncMock(side_effect=RuntimeError("cache invalidation failed"))
    monkeypatch.setattr(integrations.tool_registry, "invalidate_tenant_state", MagicMock())
    monkeypatch.setattr(integrations, "get_agent_registry", lambda: MagicMock(invalidate_cache=invalidate_registry))

    response = client.post(f"/api/v1/integrations/{_NATIVE_PROVIDER_ID}/install")

    assert response.status_code == 500
    assert _error_message(response, "native_install_unconfirmed") == (
        "Installation could not be confirmed. Refresh integration status before starting another install."
    )
    integrations.tool_registry.invalidate_tenant_state.assert_called_once()
    invalidate_registry.assert_awaited_once()


def test_install_external_key_integration_rejects_catalog_install(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    response = client.post("/api/v1/integrations/perplexity/install")

    assert response.status_code == 400
    assert _error_message(response, "integration_catalog_install_unsupported") == (
        "Integration 'perplexity' is configured by saving credentials, not catalog install."
    )


def test_install_slack_rejects_catalog_install(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    response = client.post("/api/v1/integrations/slack_agent/install")

    assert response.status_code == 400
    assert (
        _error_message(response, "integration_catalog_install_unsupported")
        == "Integration 'slack_agent' is managed through its dedicated OAuth endpoints."
    )


def test_install_unknown_integration_returns_404(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    response = client.post("/api/v1/integrations/not_an_integration/install")

    assert response.status_code == 404
    assert _error_message(response, "integration_not_found") == "Unknown integration id 'not_an_integration'."


# ---------------------------------------------------------------------------
# DELETE
# ---------------------------------------------------------------------------


def test_delete_integration_deletes_the_workspace_key(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    service.delete_integration = AsyncMock(return_value=True)
    _install_key_store(monkeypatch, service)

    response = client.delete("/api/v1/integrations/perplexity")

    assert response.status_code == 200
    assert response.json() == {"success": True}
    service.delete_integration.assert_awaited_once_with(provider_id="perplexity", audit_principal=ANY)
    assert service.delete_integration.await_args.kwargs["audit_principal"].user_id == canonical_test_user_id(
        "auth0|user_123"
    )


def test_delete_unknown_integration_returns_404(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    _install_key_store(monkeypatch, service)

    response = client.delete("/api/v1/integrations/nope")

    assert response.status_code == 404
    assert _error_message(response, "integration_not_found") == "Unknown integration id 'nope'."
    service.delete_integration.assert_not_called()


def test_delete_native_integration_rejects_external_key_storage(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    client = TestClient(app)

    service = AsyncMock()
    _install_key_store(monkeypatch, service)

    response = client.delete(f"/api/v1/integrations/{_NATIVE_PROVIDER_ID}")

    assert response.status_code == 400
    assert _error_message(response, "integration_credential_update_unsupported") == (
        f"Integration '{_NATIVE_PROVIDER_ID}' does not support credential updates through this endpoint."
    )
    service.delete_integration.assert_not_called()


@pytest.mark.parametrize(
    ("method", "suffix", "payload", "service_method"),
    [
        (
            "patch",
            "",
            {
                "expected_revision": 1,
                "display_name": "Orders",
                "description": "Read orders",
                "base_url": "https://api.example.com",
            },
            "update_integration",
        ),
        ("put", "/operations", {"expected_revision": 1, "operations": [], "agent_ids": []}, "replace_operations"),
    ],
)
@pytest.mark.parametrize("revision_conflict", [True, False])
def test_only_true_custom_api_revision_conflicts_return_409(
    monkeypatch, method, suffix, payload, service_method, revision_conflict
):
    from agentflow_core.tools.custom_api_service import CustomApiRevisionConflict

    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    failure = (
        CustomApiRevisionConflict("Integration revision conflict: expected 1, found 2")
        if revision_conflict
        else RuntimeError("storage failed with api_key=never-expose-this-secret")
    )
    service = get_custom_api_integration_service()
    monkeypatch.setattr(service, service_method, AsyncMock(side_effect=failure))
    response = getattr(TestClient(app, raise_server_exceptions=False), method)(
        f"/api/v1/integrations/{_custom_api_record().id}{suffix}",
        json=payload,
    )
    assert response.status_code == (409 if revision_conflict else 500)
    assert "never-expose-this-secret" not in response.text
    if revision_conflict:
        assert (
            _error_message(response, "integration_revision_conflict")
            == "Integration revision conflict: expected 1, found 2"
        )
    call = getattr(service, service_method).await_args.kwargs
    assert call["actor_principal_kind"] == "human"


def test_custom_api_delete_redacts_validation_diagnostics(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    monkeypatch.setattr(
        get_custom_api_integration_service(),
        "delete_integration",
        AsyncMock(side_effect=ValueError("Invalid input api_key=never-expose-this-secret")),
    )
    response = TestClient(app).delete(f"/api/v1/integrations/{_custom_api_record().id}")
    assert response.status_code == 400
    assert "never-expose-this-secret" not in response.text
    assert "REDACTED" in response.json()["detail"]


@pytest.mark.parametrize("intent_failed", [True, False])
def test_native_install_audit_errors_distinguish_unstarted_from_possibly_committed(
    monkeypatch, _stub_native_integration_service, intent_failed
):
    from agentflow_core.integrations.native_provisioning import (
        NativeIntegrationAuditUnavailable,
        NativeIntegrationInstallUnconfirmed,
    )

    app = _build_test_app()
    app.dependency_overrides[integrations.get_current_principal] = _user_principal
    operation_id = "8f4e3b2a-0000-4000-8000-111111111111"
    _stub_native_integration_service.install.side_effect = (
        NativeIntegrationAuditUnavailable("Install was not started because its audit record is unavailable")
        if intent_failed
        else NativeIntegrationInstallUnconfirmed(operation_id)
    )
    invalidation = AsyncMock()
    monkeypatch.setattr(integrations.tool_registry, "invalidate_tenant_state", MagicMock())
    monkeypatch.setattr(integrations, "invalidate_agent_runtime_cache", invalidation)
    response = TestClient(app).post(f"/api/v1/integrations/{_NATIVE_PROVIDER_ID}/install")
    assert response.status_code == 503
    if intent_failed:
        assert _error_object(response, "native_install_not_started") == {
            "error": "native_install_not_started",
            "message": "The install was not started because its audit record could not be written. Try again.",
        }
        invalidation.assert_not_awaited()
    else:
        assert _error_object(response, "native_install_unconfirmed") == {
            "message": ("Installation may have completed. Refresh integration status before starting another install."),
            "operation_id": operation_id,
            "error": "native_install_unconfirmed",
        }
        invalidation.assert_awaited_once()
