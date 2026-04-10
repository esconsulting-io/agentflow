import pytest
from fastapi.testclient import TestClient

from main import app

# Mark all tests in this module
pytestmark = [pytest.mark.api, pytest.mark.slow]


@pytest.mark.asyncio
async def test_kb_router_list_endpoint_smoke():
    client = TestClient(app)
    resp = client.get("/api/knowledge-bases")
    assert resp.status_code == 200
    data = resp.json()
    assert isinstance(data, list)
