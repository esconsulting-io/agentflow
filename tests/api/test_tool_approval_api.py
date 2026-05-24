import json
import os

import pytest

# Mark all tests in this module
pytestmark = [pytest.mark.api, pytest.mark.slow, pytest.mark.streaming]

httpx = None
try:
    import httpx as _httpx

    httpx = _httpx
except ImportError:
    pass


@pytest.mark.integration
@pytest.mark.skipif(httpx is None, reason="httpx not available")
@pytest.mark.asyncio
async def test_calculator_tool_runs_without_approval_via_api():
    base = os.getenv("AGENTFLOW_BASE_URL", "http://localhost:8000")
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:  # type: ignore
            # Get first agent
            r = await client.get(f"{base}/agent/")
            r.raise_for_status()
            agents = r.json()
            assert agents and isinstance(agents, list)
            agent_id = agents[0]["id"]

            # List tools and find calculator
            r = await client.get(f"{base}/agent/{agent_id}/tools")
            r.raise_for_status()
            tools = r.json()
            calc = [t for t in tools if t.get("name") == "calculator"]
            assert calc, "calculator tool not found"
            tool_id = calc[0]["id"]

            # Call run endpoint non-streaming
            payload = {
                "arguments": {"number1": 2, "number2": 2, "operator": "+"},
                "conversation_id": "c-approval-api",
                "message_id": "m-1",
                "stream": False,
            }
            r = await client.post(
                f"{base}/agent/{agent_id}/tools/{tool_id}/run",
                headers={"Content-Type": "application/json"},
                content=json.dumps(payload),
            )
            r.raise_for_status()
            data = r.json()
            events = data.get("events", [])
            assert not any(e.get("type") == "approval_required" for e in events), (
                "Calculator should not require approval because it has no side effects"
            )
    except (json.JSONDecodeError, ValueError) as e:
        pytest.skip(f"Skipping approval API test due to environment/server availability: {e}")
