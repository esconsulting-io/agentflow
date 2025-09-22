import json
import os
import uuid

import pytest
import requests


@pytest.mark.integration
def test_live_sse_grok4_streaming():
    """Live SSE streaming test against running server on localhost:8000.
    - Requires server to be running and `XAI_API_KEY` set in server env.
    - Skips if server is not reachable or XAI key not present.
    """
    base_url = os.getenv("AGENTFLOW_BASE_URL", "http://localhost:8000")

    # Skip if server not running
    try:
        resp = requests.get(f"{base_url}/agents", timeout=3)
    except Exception:
        pytest.skip("AgentFlow server not running on localhost:8000")

    if resp.status_code != 200:
        pytest.skip(f"Server returned {resp.status_code} for /agents")

    agents = (
        resp.json()
        if resp.headers.get("content-type", "").startswith("application/json")
        else []
    )
    master = next((a for a in agents if a.get("name") == "MasterAgent"), None)
    if not master or not master.get("id"):
        pytest.skip("MasterAgent not registered on server")

    # Require XAI key to be set in environment (likely needed on server side)
    if not os.getenv("XAI_API_KEY"):
        pytest.skip("XAI_API_KEY not set in environment; skipping live Grok-4 test")

    payload = {
        "message": "Say hello in one sentence.",
        "stream": True,
        "verbose": False,
        "conversation_id": str(uuid.uuid4()),
        "message_id": str(uuid.uuid4()),
        "model_override": "xai/grok-4",
    }

    r = requests.post(f"{base_url}/agent/{master['id']}/chat", json=payload, timeout=60)

    assert r.status_code == 200, f"Unexpected status: {r.status_code} {r.text[:200]}"

    # Parse SSE payload
    lines = r.text.splitlines()
    data_lines = [line[6:] for line in lines if line.startswith("data: ")]

    # Should have at least one SSE event
    assert len(data_lines) > 0, "No SSE data lines received"

    # Sanity: JSON parseable or non-empty text
    try:
        first = json.loads(data_lines[0])
        assert isinstance(first, (dict, list))
    except Exception:
        assert len(data_lines[0].strip()) > 0
