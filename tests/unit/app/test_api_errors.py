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
