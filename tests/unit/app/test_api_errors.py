import asyncio
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
import pytest

from app import asgi
from app.middleware import auth0_middleware
from app.middleware.public_routes import public_docs_enabled
from main import app


@pytest.fixture(autouse=True)
def _reset_env_toggle_caches():
    # _structured_errors_enabled() and public_docs_enabled() each resolve the
    # env once via functools.cache; these tests flip the env and need fresh reads.
    asgi._structured_errors_enabled.cache_clear()
    public_docs_enabled.cache_clear()
    yield
    asgi._structured_errors_enabled.cache_clear()
    public_docs_enabled.cache_clear()


def test_structured_errors_include_legacy_detail_and_request_id(monkeypatch):
    monkeypatch.setattr(auth0_middleware.settings, "DEV_AUTH_BYPASS", False)
    monkeypatch.setenv("AGENTFLOW_STRUCTURED_ERRORS", "true")

    response = TestClient(app).get("/api/v1/knowledge-bases", headers={"X-Request-ID": "req-test-123"})

    assert response.status_code == 401
    body = response.json()
    assert body["detail"] == "Authentication required"
    assert body["code"] == "authentication_required"
    assert body["message"] == "Authentication required"
    assert body["request_id"] == "req-test-123"
    assert response.headers["X-Request-ID"] == "req-test-123"


def test_public_docs_default_off_outside_non_production(monkeypatch):
    monkeypatch.delenv("AGENTFLOW_ENABLE_PUBLIC_DOCS", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "prod")

    assert asgi.public_api_docs_enabled() is False


def test_public_docs_can_be_explicitly_enabled(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.setenv("AGENTFLOW_ENABLE_PUBLIC_DOCS", "true")

    assert asgi.public_api_docs_enabled() is True


def test_cors_wraps_request_size_limit_errors():
    middleware_order = [middleware.cls.__name__ for middleware in app.user_middleware]

    assert middleware_order.index("CORSMiddleware") < middleware_order.index("RequestSizeLimitMiddleware")


def test_cors_exposes_retry_contract_headers_to_allowed_origin():
    """The SPA runs on another origin and must read the busy-turn retry contract headers."""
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
    assert exposed == {"retry-after", "x-agentflow-error-code", "x-next-cursor"}
    assert response.headers["Retry-After"] == "30"
    assert response.headers["X-AgentFlow-Error-Code"] == "root_turn_busy"


def test_budget_enforcement_unavailable_maps_to_actionable_503(monkeypatch):
    """Fail-closed budget enforcement without Redis must name its cause, not 500."""
    monkeypatch.setenv("AGENTFLOW_STRUCTURED_ERRORS", "true")
    from framework.llm.litellm_service import BudgetEnforcementUnavailable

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
    monkeypatch.setenv("AGENTFLOW_STRUCTURED_ERRORS", "true")
    from framework.services.s3_service import TenantStorageNotProvisioned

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
    monkeypatch.setenv("AGENTFLOW_STRUCTURED_ERRORS", "true")
    from framework.services.s3_service import TenantStorageUnavailable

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
def test_chat_registry_failures_release_admission_and_preserve_error_contract(monkeypatch, stream, failure):
    """Cold lookup errors cross the real registry/chat/HTTP boundary, freeing retries."""
    from app.endpoints import execution, shared
    from app.middleware.auth0_middleware import get_current_principal, get_current_user
    from framework.agents import database_registry
    from framework.bootstrap import tenant_bootstrap
    from framework.execution import request_lock
    from framework.streaming import capacity
    from tests.fixtures.principals import authenticated_principal_fixture
    from tests.fixtures.settings import user_settings_fixture

    monkeypatch.setenv("AGENTFLOW_STRUCTURED_ERRORS", "true")
    asgi._structured_errors_enabled.cache_clear()
    principal = authenticated_principal_fixture(user_id="auth0|retry-test", tenant_name="tenant-a")
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: principal)
    monkeypatch.setitem(app.dependency_overrides, get_current_principal, lambda: principal)
    registry = database_registry.DatabaseBackedRegistry()
    monkeypatch.setattr(shared, "get_agent_registry", lambda: registry)
    monkeypatch.setattr(database_registry, "get_current_tenant", lambda: "tenant-a")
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
    monkeypatch.setattr(execution, "_load_user_settings", AsyncMock(return_value=user_settings_fixture()))
    monkeypatch.setattr(execution, "_resolve_request_tool_context_admin", AsyncMock(return_value=False))
    # Own local admission state; Redis is an external boundary, not the failure under test.
    monkeypatch.setattr(request_lock.config_settings, "REDIS_URL", "")
    monkeypatch.setattr(request_lock, "get_shared_redis", AsyncMock(return_value=None))
    monkeypatch.setattr(request_lock, "_local_locks", {})
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(capacity, "_sse_semaphore", semaphore)
    monkeypatch.setattr(capacity, "_shutting_down", False)
    monkeypatch.setattr(capacity, "_try_acquire_distributed_sse_slot", AsyncMock(return_value=(True, ())))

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


@pytest.mark.parametrize("structured_errors", ["true", "false"])
def test_request_validation_errors_render_request_invalid_api_error_body(monkeypatch, structured_errors):
    """Malformed requests get one ``request_invalid`` body whatever the structured-error toggle says."""
    from pydantic import BaseModel, ConfigDict

    monkeypatch.setenv("AGENTFLOW_STRUCTURED_ERRORS", structured_errors)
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
    }
    assert "secret-value" not in response.text
    assert response.headers["Access-Control-Allow-Origin"] == "http://localhost:8080"


def test_openapi_documents_request_validation_errors_as_api_error_body():
    schema = app.openapi()

    schemas = schema["components"]["schemas"]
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
