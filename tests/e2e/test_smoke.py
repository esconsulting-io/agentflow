"""Smoke tests — verify the FastAPI app boots and serves health checks.

These run without external services (no DB, no Redis, no API keys).
"""

from httpx import ASGITransport, AsyncClient
import pytest

pytestmark = [pytest.mark.smoke, pytest.mark.critical]


@pytest.fixture
async def client():
    from app.asgi import app

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def test_health_endpoint_returns_200(client):
    resp = await client.get("/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] in ("healthy", "degraded")
    assert "timestamp" in data
    assert "checks" in data


async def test_openapi_schema_loads(client):
    resp = await client.get("/openapi.json")
    assert resp.status_code == 200
    schema = resp.json()
    assert "paths" in schema
    assert "/health" in schema["paths"]


async def test_artifact_types_endpoint_requires_auth(client, monkeypatch):
    # /api/v1/artifacts/types calls get_database(), which requires the
    # tenant ContextVar set by the Auth0 dependency. Pin DEV_AUTH_BYPASS
    # off so the smoke test enforces the auth contract regardless of the
    # caller's local env.
    from framework.middleware import auth0_middleware

    monkeypatch.setattr(auth0_middleware.settings, "DEV_AUTH_BYPASS", False)
    resp = await client.get("/api/v1/artifacts/types")
    assert resp.status_code == 401
