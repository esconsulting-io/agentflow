"""Smoke tests — verify the FastAPI app boots and serves health checks.

These run without external services (no DB, no Redis, no API keys).
"""

import pytest
from httpx import ASGITransport, AsyncClient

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


async def test_artifact_types_endpoint(client):
    resp = await client.get("/artifacts/types")
    assert resp.status_code == 200
    types = resp.json()
    assert isinstance(types, list)
    type_names = [t["type"] for t in types]
    assert "report" in type_names
    assert "draft_email" in type_names
