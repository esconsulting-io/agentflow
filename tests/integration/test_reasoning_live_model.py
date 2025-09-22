import json
import os

import pytest
from fastapi.testclient import TestClient

from main import app

REASONING_MODEL = os.getenv("REASONING_TEST_MODEL")  # e.g., "openai/o3"
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")


@pytest.mark.integration
@pytest.mark.skipif(
    not REASONING_MODEL or not OPENAI_API_KEY,
    reason="Reasoning model or API key not configured",
)
def test_live_reasoning_stream_deltas():
    with TestClient(app) as client:
        body = {
            "prompt": "Think step by step and then answer: What is 12 + 7?",
            "model": REASONING_MODEL,
            "stream": True,
            "include_reasoning": True,
            "reasoning_effort": "medium",
            "max_tokens": 64,
        }
        headers = {"Accept": "text/event-stream"}

        found_reasoning = False
        with client.stream(
            "POST", "/llm/chat", json=body, headers=headers, timeout=60
        ) as resp:
            assert resp.status_code == 200
            for line in resp.iter_lines():
                if not line:
                    continue
                if isinstance(line, bytes):
                    line = line.decode()
                if not line.startswith("data: "):
                    continue
                payload_str = line[6:].strip()
                if payload_str == "[DONE]":
                    break
                try:
                    obj = json.loads(payload_str)
                except Exception:
                    continue
                reasoning_meta = (obj.get("metadata") or {}).get("reasoning") or {}
                if reasoning_meta.get("delta"):
                    # We received live reasoning text
                    assert isinstance(reasoning_meta["delta"], str)
                    assert reasoning_meta["delta"].strip() != ""
                    found_reasoning = True
        assert (
            found_reasoning
        ), "Expected live reasoning deltas from the reasoning-capable model"
