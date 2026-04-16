import io
import json
import zipfile

from fastapi.testclient import TestClient
import pytest

from app.asgi import app

# Mark all tests in this module
pytestmark = [
    pytest.mark.api,
    pytest.mark.mock_only,
    pytest.mark.slow,
    pytest.mark.sub_agents,
]


def test_export_mcp_bundle_smoke():
    client = TestClient(app)

    # Locate MasterAgent id
    agents_resp = client.get("/agents")
    if agents_resp.status_code in {401, 403}:
        pytest.skip("Auth enforced; skipping MCP export smoke test without DEV_AUTH_BYPASS")
    assert agents_resp.status_code == 200
    agents = agents_resp.json()
    if not agents:
        pytest.skip("No agents registered; skipping MCP export smoke test")
    master = next((a for a in agents if a.get("name") == "MasterAgent"), None)
    if not master:
        pytest.skip("MasterAgent not found; skipping MCP export smoke test")

    # List sub-agents
    subs_resp = client.get(f"/agent/{master['id']}/subagents")
    assert subs_resp.status_code == 200
    subagents = subs_resp.json()

    # If none, skip (CI safe)
    if not subagents:
        pytest.skip("No sub-agents available to export")

    sub = subagents[0]
    sub_id = sub.get("id") or sub.get("name")

    # Export bundle
    export_resp = client.post(
        f"/agent/{master['id']}/subagents/{sub_id}/export/mcp",
        json={
            "include_tools": True,
            "include_kbs": False,
            "kb_backend": None,
            "include_services": [],
            "include_env_values": None,
            "runtime_mode": "standalone",
        },
    )
    assert export_resp.status_code == 200
    data = export_resp.content
    zf = zipfile.ZipFile(io.BytesIO(data))

    # Basic content checks
    names = set(zf.namelist())
    assert "mcp_server.py" in names
    assert "requirements.txt" in names
    assert "README.md" in names
    assert "config/sub_agent.json" in names

    # Validate sub_agent.json parse
    with zf.open("config/sub_agent.json") as f:
        cfg = json.loads(f.read().decode("utf-8"))
        assert "name" in cfg
