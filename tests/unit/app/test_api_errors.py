import asyncio
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
import pytest

from agentflow_core.app import asgi
from agentflow_core.app.middleware.public_routes import public_docs_enabled
from agentflow_core.main import app
from tests.fixtures.process_settings import configure_process_settings, reset_process_settings
from tests.fixtures.sse_capacity import install_sse_capacity


@pytest.fixture(autouse=True)
def _reset_env_toggle_caches():
    public_docs_enabled.cache_clear()
    yield
    public_docs_enabled.cache_clear()


def test_structured_errors_include_legacy_detail_and_request_id(monkeypatch):
    configure_process_settings(monkeypatch, ENVIRONMENT="development")

    response = TestClient(app).get("/api/v1/knowledge-bases", headers={"X-Request-ID": "req-test-123"})

    assert response.status_code == 401
    body = response.json()
    assert body["detail"] == "Authentication required"
    assert body["code"] == "bearer_token_required"
    assert response.headers["X-AgentFlow-Error-Code"] == body["code"]
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert body["message"] == "Authentication required"
    assert body["request_id"] == "req-test-123"
    assert response.headers["X-Request-ID"] == "req-test-123"


def test_router_errors_include_correlation_and_preserve_allow_header():
    client = TestClient(app)
    missing = client.get("/_missing_agentflow_route", headers={"X-Request-ID": "missing-route"})
    assert missing.status_code == 404
    assert missing.json()["code"] == "not_found"
    assert missing.json()["request_id"] == "missing-route"
    wrong_method = client.post("/health")
    assert wrong_method.status_code == 405
    assert wrong_method.json()["code"] == "method_not_allowed"
    assert "GET" in wrong_method.headers["allow"]


def test_public_docs_default_off_outside_non_production(monkeypatch):
    reset_process_settings(monkeypatch, "AGENTFLOW_ENABLE_PUBLIC_DOCS")
    configure_process_settings(monkeypatch, ENVIRONMENT="prod")

    assert asgi.public_api_docs_enabled() is False


def test_public_docs_can_be_explicitly_enabled(monkeypatch):
    configure_process_settings(monkeypatch, ENVIRONMENT="prod")
    configure_process_settings(monkeypatch, AGENTFLOW_ENABLE_PUBLIC_DOCS="true")

    assert asgi.public_api_docs_enabled() is True


def test_cors_wraps_request_size_limit_errors():
    middleware_order = [middleware.cls.__name__ for middleware in app.user_middleware]

    assert middleware_order.index("CORSMiddleware") < middleware_order.index("RequestSizeLimitMiddleware")


def test_cors_exposes_retry_contract_headers_to_allowed_origin():
    """The SPA must read busy-turn retry and MCP revocation headers across origins."""
    from fastapi import HTTPException

    route_path = "/_test/root-turn-busy"

    @app.get(route_path)
    async def _raise_root_turn_busy():
        raise HTTPException(
            status_code=503,
            detail="root_turn_busy: Another turn on this conversation is still running. Retry shortly.",
            headers={"Retry-After": "30", "X-AgentFlow-Error-Code": "root_turn_busy"},
        )

    try:
        response = TestClient(app).get(route_path, headers={"Origin": "http://localhost:8080"})
    finally:
        app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", None) != route_path]

    assert response.status_code == 503
    assert response.headers["Access-Control-Allow-Origin"] == "http://localhost:8080"
    exposed = {h.strip().lower() for h in response.headers["Access-Control-Expose-Headers"].split(",")}
    assert exposed == {
        "retry-after",
        "x-agentflow-error-code",
        "x-next-cursor",
        "x-request-id",
        "mcp-revocation-status",
    }
    assert response.headers["Retry-After"] == "30"
    assert response.headers["X-AgentFlow-Error-Code"] == response.json()["code"] == "root_turn_busy"
    assert response.json()["retry_after_seconds"] == 30


def test_unhandled_error_keeps_generated_correlation_after_middleware_unwinds(monkeypatch):
    from uuid import UUID

    configure_process_settings(monkeypatch, ENVIRONMENT="development")
    route_path = "/_test/unhandled-correlation"

    @app.get(route_path)
    async def fail():
        raise RuntimeError("handler failed")

    try:
        response = TestClient(app, raise_server_exceptions=False).get(route_path)
    finally:
        app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", None) != route_path]

    assert response.status_code == 500
    body = response.json()
    assert str(UUID(response.headers["X-Request-ID"])) == body["request_id"]
    assert body["message"] == body["detail"] == "Internal server error"


def test_budget_enforcement_unavailable_maps_to_actionable_503(monkeypatch):
    """Fail-closed budget enforcement without Redis must name its cause, not 500."""
    from agentflow_core.llm.litellm_service import BudgetEnforcementUnavailable

    route_path = "/_test/budget-unavailable"

    @app.get(route_path)
    async def _raise_budget_unavailable():
        raise BudgetEnforcementUnavailable("Budget enforcement requires Redis but REDIS_URL is not configured")

    try:
        response = TestClient(app, raise_server_exceptions=False).get(route_path)
    finally:
        app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", None) != route_path]

    assert response.status_code == 503
    body = response.json()
    assert body["code"] == "budget_enforcement_unavailable"
    assert "REDIS_URL" in body["message"]


def test_tenant_storage_not_provisioned_maps_to_safe_actionable_503(monkeypatch):
    """A missing tenant bucket is an operator problem without leaking its identifier."""
    from agentflow_core.storage.s3_service import TenantStorageNotProvisioned

    route_path = "/_test/storage-unprovisioned"

    @app.get(route_path)
    async def _raise_storage_unprovisioned():
        raise TenantStorageNotProvisioned("tenant-a", "agentflow-dev-tenant-a-pipeline")

    try:
        response = TestClient(app, raise_server_exceptions=False).get(route_path)
    finally:
        app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", None) != route_path]

    assert response.status_code == 503
    body = response.json()
    assert body["code"] == "tenant_storage_not_provisioned"
    assert "agentflow-dev-tenant-a-pipeline" not in body["message"]
    assert "administrator" in body["message"]


def test_tenant_storage_policy_failure_maps_to_actionable_503(monkeypatch):
    from agentflow_core.storage.s3_service import TenantStorageUnavailable

    route_path = "/_test/storage-unavailable"

    @app.get(route_path)
    async def _raise_storage_unavailable():
        raise TenantStorageUnavailable(
            "tenant-a",
            "agentflow-prod-tenant-a-pipeline",
            "retention policy could not be verified.",
            retryable=True,
        )

    try:
        response = TestClient(app, raise_server_exceptions=False).get(route_path)
    finally:
        app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", None) != route_path]

    assert response.status_code == 503
    assert response.headers["retry-after"] == "30"
    body = response.json()
    assert body["code"] == "tenant_storage_unavailable"
    assert body["retryable"] is True
    assert "agentflow-prod-tenant-a-pipeline" not in body["message"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("failure", ["deferred", "unavailable", "unexpected"])
def test_chat_registry_failures_release_admission_and_preserve_error_contract(
    app_dependency_overrides, monkeypatch, stream, failure
):
    """Cold lookup errors cross the real registry/chat/HTTP boundary, freeing retries."""
    from agentflow_core.app import agent_start_service as execution
    from agentflow_core.app.endpoints import shared
    from agentflow_core.app.middleware.auth import get_current_principal, get_current_user
    from agentflow_core.bootstrap import database_registry, tenant_bootstrap
    from agentflow_core.execution import request_lock
    from agentflow_core.streaming import capacity
    from tests.fixtures.principals import authenticated_principal_fixture
    from tests.fixtures.settings import user_settings_fixture

    principal = authenticated_principal_fixture(user_id="auth0|retry-test", tenant_name="tenant-a")
    app_dependency_overrides[get_current_user] = lambda: principal
    app_dependency_overrides[get_current_principal] = lambda: principal
    registry = database_registry.DatabaseBackedRegistry()
    monkeypatch.setattr(shared, "get_agent_registry", lambda: registry)
    monkeypatch.setattr(database_registry, "require_resolved_tenant_name", lambda: "tenant-a")
    db = AsyncMock()
    database = AsyncMock(return_value=db)
    if failure == "unavailable":
        database.side_effect = ConnectionError("database offline")
    monkeypatch.setattr(database_registry, "get_database", database)
    bootstrap = AsyncMock(side_effect=tenant_bootstrap.TenantBootstrapDeferred("tenant-a"))
    if failure == "unexpected":
        bootstrap.side_effect = TypeError("unexpected bootstrap defect")
    monkeypatch.setattr(tenant_bootstrap, "bootstrap_tenant", bootstrap)
    factory = AsyncMock()
    monkeypatch.setattr(database_registry.AgentFactory, "create_from_db", factory)
    monkeypatch.setattr(execution, "load_user_settings", AsyncMock(return_value=user_settings_fixture()))
    monkeypatch.setattr(
        "agentflow_core.app.endpoints.request_context.is_tenant_admin_principal", AsyncMock(return_value=False)
    )
    # Own local admission state; Redis is an external boundary, not the failure under test.
    monkeypatch.setattr(request_lock.config_settings, "REDIS_URL", "")
    monkeypatch.setattr(request_lock, "get_shared_redis", AsyncMock(return_value=None))
    monkeypatch.setattr(request_lock._local, "entries", {})
    semaphore = asyncio.Semaphore(1)
    install_sse_capacity(monkeypatch, semaphore=semaphore)
    # No shared Redis outside production: admission is this replica's semaphore alone.
    monkeypatch.setattr(capacity, "get_shared_redis", AsyncMock(return_value=None))

    client = TestClient(app, raise_server_exceptions=False)
    for _ in range(2):
        response = client.post(
            "/api/v1/agents/agent-retry/chat",
            json={"message": "hello", "message_id": "retry-message", "stream": stream},
        )
        # Repeating the exact message also proves the request lock was released.
        if failure == "unexpected":
            assert response.status_code == 500
            assert response.json()["detail"] == "Internal error"
        else:
            assert response.status_code == 503, response.text
            body = response.json()
            if failure == "deferred":
                assert response.headers["retry-after"] == "5"
                assert body["code"] == "tenant_bootstrap_deferred"
                assert body["retryable"] is True
                assert "tenant-a" not in body["message"]
            else:
                assert body["code"] == "agent_registry_unavailable"
        assert semaphore._value == 1

    if failure == "deferred":
        assert bootstrap.await_count == 1  # The second request honors the existing cooldown.
    factory.assert_not_awaited()
    db.list_agents.assert_not_awaited()


def test_request_validation_errors_render_request_invalid_api_error_body(monkeypatch):
    """Malformed requests get one ``request_invalid`` body across the HTTP boundary."""
    from pydantic import BaseModel, ConfigDict

    route_path = "/_test/request-validation"

    class _Payload(BaseModel):
        model_config = ConfigDict(extra="forbid")
        name: str
        limit: int

    @app.post(route_path)
    async def _accept_payload(payload: _Payload) -> dict[str, str]:
        return {"name": payload.name}

    try:
        response = TestClient(app).post(
            route_path,
            json={"limit": "secret-value", "unknown": True},
            headers={"Origin": "http://localhost:8080"},
        )
    finally:
        app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", None) != route_path]

    assert response.status_code == 422
    assert response.json() == {
        "request_id": response.headers["X-Request-ID"],
        "code": "request_invalid",
        "message": "Request validation failed.",
        "details": {
            "errors": [
                {"loc": ["body", "name"], "msg": "Field required", "type": "missing"},
                {
                    "loc": ["body", "limit"],
                    "msg": "Input should be a valid integer, unable to parse string as an integer",
                    "type": "int_parsing",
                },
                {"loc": ["body", "unknown"], "msg": "Extra inputs are not permitted", "type": "extra_forbidden"},
            ]
        },
        "detail": response.json()["details"]["errors"],
    }
    assert response.headers["X-Request-ID"]
    assert "x-request-id" in response.headers["Access-Control-Expose-Headers"].lower().split(", ")
    assert "secret-value" not in response.text
    assert response.headers["Access-Control-Allow-Origin"] == "http://localhost:8080"


def test_openapi_documents_request_validation_errors_as_api_error_body():
    schema = app.openapi()

    schemas = schema["components"]["schemas"]
    assert {"code", "message", "details", "request_id"} == set(schemas["ApiErrorBody"]["required"])
    assert "HTTPValidationError" not in schemas
    assert "ValidationError" not in schemas
    validation_responses = [
        operation["responses"]["422"]["content"]["application/json"]["schema"]
        for operations in schema["paths"].values()
        for operation in operations.values()
        if "422" in operation.get("responses", {})
    ]
    assert validation_responses
    assert all(response == {"$ref": "#/components/schemas/ApiErrorBody"} for response in validation_responses)
    chat_responses = schema["paths"]["/api/v1/agents/{agent_id}/chat"]["post"]["responses"]
    assert chat_responses["422"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ApiErrorBody"
    }


def test_platform_credential_failure_maps_to_safe_retryable_503(caplog):
    from agentflow_core.llm.providers.secrets_manager import PlatformSecretUnavailable

    route_path = "/_test/platform-credential-unavailable"

    @app.get(route_path)
    async def unavailable():
        try:
            raise RuntimeError("private-secret-authority-marker")
        except RuntimeError as cause:
            raise PlatformSecretUnavailable("private-secret-authority-marker") from cause

    try:
        response = TestClient(app, raise_server_exceptions=False).get(route_path)
    finally:
        app.router.routes[:] = [route for route in app.router.routes if getattr(route, "path", None) != route_path]
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "30"
    body = response.json()
    assert body["code"] == "platform_credential_unavailable"
    assert body["message"] == "Platform credentials are temporarily unavailable. Retry shortly."
    assert body["retryable"] is True
    assert body["error_source"] == "agentflow"
    assert body["error_category"] == "required_context"
    assert "private-secret-authority-marker" not in response.text + caplog.text


def test_domain_conversation_denial_preserves_http_not_found_contract(monkeypatch):
    from types import SimpleNamespace

    from agentflow_core import conversation_access
    from agentflow_core.conversations import access_control_service

    monkeypatch.setattr(conversation_access, "ConversationGrantStore", lambda owner: owner)
    from tests.fixtures.principals import canonical_test_user_id

    monkeypatch.setattr(
        conversation_access,
        "get_database",
        AsyncMock(
            return_value=SimpleNamespace(
                verify_conversation_access=AsyncMock(return_value=False),
            )
        ),
    )
    route_path = "/_test/conversation-domain-denial"

    @app.get(route_path)
    async def denied():
        await access_control_service.require_conversation_access(
            "conv_unavailable", canonical_test_user_id("domain-http-denial"), required_access_level="editor"
        )

    try:
        response = TestClient(app).get(route_path, headers={"X-Request-ID": "conversation-denial-proof"})
    finally:
        app.router.routes[:] = [route for route in app.router.routes if getattr(route, "path", None) != route_path]
    assert response.status_code == 404
    assert response.json() == {
        "details": None,
        "code": "domain_not_found",
        "message": "Conversation not found",
        "detail": "Conversation not found",
        "request_id": "conversation-denial-proof",
    }


def test_catalog_domain_lookup_failures_keep_public_400_and_404(monkeypatch):
    monkeypatch.setattr("agentflow_core.agents.catalog.AgentDefinitionStore", lambda db: db)
    from types import SimpleNamespace

    from agentflow_core.agents import catalog as agent_catalog_service

    database = AsyncMock(return_value=SimpleNamespace(get_agent=AsyncMock(return_value=None)))
    monkeypatch.setattr(agent_catalog_service, "get_database", database)
    route_path = "/_test/catalog-domain-lookup"

    @app.get(route_path)
    async def lookup(agent_id: str):
        return await agent_catalog_service.get_active_agent_catalog_entry(agent_id)

    client = TestClient(app)
    try:
        invalid = client.get(route_path, params={"agent_id": " "}, headers={"X-Request-ID": "catalog-invalid-proof"})
        assert invalid.status_code == 400
        assert invalid.json() == {
            "details": None,
            "code": "domain_invalid_request",
            "message": "Agent ID is required",
            "detail": "Agent ID is required",
            "request_id": "catalog-invalid-proof",
        }
        database.assert_not_awaited()
        missing = client.get(
            route_path, params={"agent_id": "agent-missing"}, headers={"X-Request-ID": "catalog-missing-proof"}
        )
        assert missing.status_code == 404
        assert missing.json() == {
            "details": None,
            "code": "domain_not_found",
            "message": "Agent with ID 'agent-missing' not found",
            "detail": "Agent with ID 'agent-missing' not found",
            "request_id": "catalog-missing-proof",
        }
    finally:
        app.router.routes[:] = [route for route in app.router.routes if getattr(route, "path", None) != route_path]


def test_expected_api_error_uses_correlated_core_envelope_in_every_environment(monkeypatch):
    from agentflow_core.app.api_errors import ApiError
    from agentflow_core.error_codes import ErrorCode

    route_path = "/_test/expected-error-correlation"
    protected = {"resource_id": "owned-fixture", "gate": {"reason": "approval_required"}, "optional": None}

    @app.get(route_path)
    async def expected_failure():
        raise ApiError(409, ErrorCode.CONFLICT, "Approval is required.", protected)

    try:
        for environment in ("development", "production"):
            configure_process_settings(monkeypatch, ENVIRONMENT=environment)
            monkeypatch.setattr(asgi.settings, "ENVIRONMENT", environment)
            request_id = f"expected-error-{environment}"
            response = TestClient(app).get(route_path, headers={"X-Request-ID": request_id})
            assert response.status_code == 409
            assert response.headers["X-Request-ID"] == request_id
            assert response.headers.get_list("X-Request-ID") == [request_id]
            assert response.headers["X-AgentFlow-Error-Code"] == "conflict"
            assert response.json() == {
                "code": "conflict",
                "message": "Approval is required.",
                "details": protected,
                "request_id": request_id,
                "detail": {
                    "code": "conflict",
                    "error_code": "conflict",
                    "message": "Approval is required.",
                    **protected,
                },
            }
    finally:
        app.router.routes[:] = [route for route in app.router.routes if getattr(route, "path", None) != route_path]
