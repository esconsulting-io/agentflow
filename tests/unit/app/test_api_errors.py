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


def test_catalog_readiness_maps_to_retryable_503_without_replaying_work(monkeypatch):
    from framework.bootstrap.catalog_readiness import TenantCatalogNotReady

    monkeypatch.setenv("AGENTFLOW_STRUCTURED_ERRORS", "true")
    route_path = "/_test/catalog-readiness"

    @app.get(route_path)
    async def unready_catalog():
        raise TenantCatalogNotReady()

    try:
        response = TestClient(app, raise_server_exceptions=False).get(
            route_path, headers={"X-Request-ID": "req-catalog-ready"}
        )
    finally:
        app.router.routes[:] = [route for route in app.router.routes if getattr(route, "path", None) != route_path]
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"
    body = response.json()
    assert body["code"] == "tenant_catalog_not_ready"
    assert body["retryable"] is True
    assert body["retry_after_seconds"] == 5
    assert body["request_id"] == "req-catalog-ready"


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


def test_tenant_bootstrap_contention_maps_to_retryable_503(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_STRUCTURED_ERRORS", "true")
    from framework.bootstrap.tenant_bootstrap import TenantBootstrapDeferred

    route_path = "/_test/tenant-bootstrap-deferred"

    @app.get(route_path)
    async def _raise_tenant_bootstrap_deferred():
        raise TenantBootstrapDeferred("tenant-a")

    try:
        response = TestClient(app, raise_server_exceptions=False).get(route_path)
    finally:
        app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", None) != route_path]

    assert response.status_code == 503
    assert response.headers["retry-after"] == "5"
    body = response.json()
    assert body["code"] == "tenant_bootstrap_deferred"
    assert body["retryable"] is True
    assert "tenant-a" not in body["message"]
