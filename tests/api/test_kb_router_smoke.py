from fastapi.testclient import TestClient
import pytest

from framework.middleware import auth0_middleware
from main import app

# Mark all tests in this module
pytestmark = [pytest.mark.api, pytest.mark.slow]


@pytest.mark.asyncio
async def test_kb_router_list_endpoint_requires_auth(monkeypatch):
    monkeypatch.setattr(auth0_middleware.settings, "DEV_AUTH_BYPASS", False)
    client = TestClient(app)
    resp = client.get("/api/v1/knowledge-bases")
    assert resp.status_code == 401
    assert resp.json() == {"detail": "Authentication required"}
