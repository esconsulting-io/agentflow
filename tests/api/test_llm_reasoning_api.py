import json
import os
from typing import Any

from fastapi.testclient import TestClient

# Ensure we use LiteLLM provider during app startup (no real API keys required)
os.environ.setdefault("LLM_PROVIDER", "litellm")

# Import the FastAPI app
from framework.services import ServiceRegistry
from main import app

# Mark all tests in this module
pytestmark = [
    pytest.mark.api,
    pytest.mark.mock_only,
    pytest.mark.real_api,
    pytest.mark.slow,
    pytest.mark.streaming,
]


class _StubLLMService:
    async def create_chat_completion(
        self,
        *,
        messages: list[dict[str, Any]],
        model: str,
        temperature: float,
        stream: bool = True,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str = "auto",
        response_format: dict[str, str] | None = None,
        max_tokens: int | None = None,
        top_p: float | None = None,
        frequency_penalty: float | None = None,
        presence_penalty: float | None = None,
        stop: list[str] | None = None,
        seed: int | None = None,
        context: Any | None = None,
        reasoning_effort: str | None = None,
        reasoning_budget_tokens: int | None = None,
    ) -> Any:
        if stream:

            async def gen():
                # Yield content delta
                yield {
                    "choices": [{"delta": {"content": "Hello"}, "finish_reason": None}]
                }
                # Yield reasoning delta to simulate live reasoning
                yield {
                    "choices": [
                        {
                            "delta": {
                                "reasoning_content": "Thinking about greeting the user."
                            },
                            "finish_reason": None,
                        }
                    ]
                }
                # Yield more content
                yield {
                    "choices": [
                        {"delta": {"content": ", world!"}, "finish_reason": None}
                    ]
                }
                # Final chunk with full message + reasoning fields (LiteLLM/OpenAI-like)
                yield {
                    "choices": [
                        {
                            "message": {
                                "content": "Hello, world!",
                                "reasoning_content": "I first greeted and then added the subject.",
                                "reasoning_summary": "Greeted then appended subject.",
                                "thinking_blocks": [
                                    {
                                        "type": "thinking",
                                        "thinking": "Decide on a friendly greeting.",
                                        "signature": "sig-1",
                                    },
                                    {
                                        "type": "thinking",
                                        "thinking": "Append subject to complete phrase.",
                                        "signature": "sig-2",
                                    },
                                ],
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 5,
                        "total_tokens": 15,
                    },
                }

            return gen()

        # Non-streaming: return a dict matching typical OpenAI/LiteLLM response
        return {
            "choices": [
                {
                    "message": {
                        "content": "Hello, world!",
                        "reasoning_content": "I first greeted and then added the subject.",
                        "reasoning_summary": "Greeted then appended subject.",
                        "thinking_blocks": [
                            {
                                "type": "thinking",
                                "thinking": "Decide on a friendly greeting.",
                                "signature": "sig-1",
                            },
                            {
                                "type": "thinking",
                                "thinking": "Append subject to complete phrase.",
                                "signature": "sig-2",
                            },
                        ],
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }


def test_llm_chat_non_stream_reasoning_fields():
    # Use TestClient to run app lifespan and endpoints
    with TestClient(app) as client:
        # Override the llm_service with our stub
        ServiceRegistry.register("llm_service", _StubLLMService())

        body = {
            "prompt": "Say hello",
            "model": "openai/gpt-5-mini",
            "stream": False,
            "include_reasoning": True,
        }
        resp = client.post("/api/llm/chat", json=body)
        assert resp.status_code == 200
        data = resp.json()

        # Validate core fields
        assert data.get("content") == "Hello, world!"
        assert data.get("model") == "openai/gpt-5-mini"
        assert isinstance(data.get("usage"), dict)

        # Validate standardized reasoning metadata
        reasoning = data.get("metadata", {}).get("reasoning", {})
        assert "has_reasoning" in reasoning
        assert "content" in reasoning
        if reasoning.get("content"):
            text = reasoning["content"]
            assert "I first greeted" in text
            assert "Greeted then appended subject." in text


def test_llm_chat_stream_reasoning_live_deltas():
    import time

    with TestClient(app) as client:
        # Override the llm_service with our stub
        ServiceRegistry.register("llm_service", _StubLLMService())

        body = {
            "prompt": "Say hello",
            "model": "openai/gpt-5-mini",
            "stream": True,
            "include_reasoning": True,
        }
        headers = {"Accept": "text/event-stream"}

        # Stream SSE and look for live reasoning deltas in standardized metadata
        with client.stream(
            "POST", "/api/llm/chat", json=body, headers=headers, timeout=5
        ) as resp:
            assert resp.status_code == 200
            found_reasoning = False
            start_time = time.time()
            line_count = 0

            for line in resp.iter_lines():
                # Timeout protection
                if time.time() - start_time > 3:
                    print(
                        f"TIMEOUT: processed {line_count} lines, found_reasoning={found_reasoning}"
                    )
                    break

                line_count += 1
                if not line:
                    continue
                if isinstance(line, bytes):
                    line = line.decode()

                print(f"Line {line_count}: {line[:100]}...")  # Debug output

                # SSE lines start with 'data: '
                if not line.startswith("data: "):
                    continue
                payload_str = line[6:].strip()
                if payload_str == "[DONE]":
                    print("Received [DONE], breaking")
                    break
                try:
                    obj = json.loads(payload_str)
                    print(f"Parsed JSON: {obj}")
                except Exception as e:
                    print(f"JSON parse error: {e}")
                    continue

                # Reasoning appears in metadata.reasoning.delta
                reasoning_meta = obj.get("metadata", {}).get("reasoning", {})
                if reasoning_meta.get("delta"):
                    print(f"Found reasoning delta: {reasoning_meta['delta']}")
                    assert "Thinking" in reasoning_meta["delta"]
                    found_reasoning = True

                # Break if we've found reasoning and hit the end
                if found_reasoning and obj.get("finish_reason") == "stop":
                    print("Found reasoning and finish_reason=stop, breaking")
                    break

            print(
                f"Final state: found_reasoning={found_reasoning}, line_count={line_count}"
            )
            assert (
                found_reasoning
            ), "Did not receive real-time reasoning delta in stream"
