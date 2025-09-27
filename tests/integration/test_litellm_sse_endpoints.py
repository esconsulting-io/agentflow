import json
import os
import uuid

import pytest

# Mark all tests in this module
pytestmark = [
    pytest.mark.integration,
    pytest.mark.mock_only,
    pytest.mark.real_api,
    pytest.mark.slow,
    pytest.mark.streaming,
    pytest.mark.sub_agents,
]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_sse_chat_with_grok4_streaming(monkeypatch):
    """End-to-end SSE streaming against in-process FastAPI app using LiteLLM and Grok-4.
    Skips if XAI_API_KEY is not set.
    """
    if not os.getenv("XAI_API_KEY"):
        pytest.skip("XAI_API_KEY not set; skipping real Grok-4 SSE test")

    # Ensure LiteLLM provider is used
    monkeypatch.setenv("LLM_PROVIDER", "litellm")

    # Import the FastAPI app after env is set so lifespan initializes LiteLLM
    import httpx

    from main import app

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test", timeout=60.0
    ) as client:
        # Get agents and find MasterAgent
        agents_resp = await client.get("/agents")
        assert agents_resp.status_code == 200
        agents = agents_resp.json()
        master = next((a for a in agents if a.get("name") == "MainAgent"), None)
        assert master and master.get("id"), "MainAgent not found"

        # Build chat payload to mirror frontend call
        payload = {
            "message": "Say hello in one sentence.",
            "stream": True,
            "verbose": False,
            "conversation_id": str(uuid.uuid4()),
            "message_id": str(uuid.uuid4()),
            # Force provider/model we want to validate
            "model_override": "xai/grok-4",
        }

        data_lines = []
        # Stream the SSE response
        async with client.stream(
            "POST", f"/agent/{master['id']}/chat", json=payload
        ) as resp:
            assert (
                resp.status_code == 200
            ), f"Unexpected status: {resp.status_code} {await resp.aread()}"
            async for line in resp.aiter_lines():
                if not line:
                    continue
                if line.startswith("data: "):
                    data_lines.append(line[6:])
                    # We only need to verify we receive at least one chunk; continue to read a few lines
                    if len(data_lines) >= 1:
                        break

        # Ensure at least one event contains content
        assert len(data_lines) > 0
        # Try parse first data line and validate minimal structure
        try:
            obj = json.loads(data_lines[0])
            # Accept either Event object or plain serialized content
            assert isinstance(obj, (dict, list))
        except Exception:
            # If not JSON (e.g., safe serialization fallback), ensure non-empty text
            assert len(data_lines[0].strip()) > 0
