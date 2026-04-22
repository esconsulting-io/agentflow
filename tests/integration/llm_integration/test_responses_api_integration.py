"""
Integration tests for Responses API -- hit real APIs.

All providers now go through litellm.aresponses(). LiteLLM bridges
non-native providers to chat-completions internally.

Requires OPENAI_API_KEY (and optionally ANTHROPIC_API_KEY, GEMINI_API_KEY) env vars.
Run with: uv run pytest tests/integration/llm_integration/test_responses_api_integration.py -v
"""

import os

import pytest

from framework.llm.litellm_service import LiteLLMService
from framework.models.executable import ExecutionContext

pytestmark = [
    pytest.mark.integration,
    pytest.mark.real_api,
    pytest.mark.slow,
    pytest.mark.llm_integration,
]


def _skip_no_key(env_var: str):
    if not os.getenv(env_var):
        pytest.skip(f"{env_var} not set")


class TestOpenAIResponsesAPIIntegration:
    @pytest.mark.asyncio
    async def test_streaming_text_response(self):
        """Verify streaming text through the Responses API adapter returns content."""
        _skip_no_key("OPENAI_API_KEY")
        service = LiteLLMService()
        meta: dict = {}
        context = ExecutionContext(call_id="integ_text")

        stream = await service.create_response(
            messages=[{"role": "user", "content": "Say just the word 'hello'."}],
            model="openai/gpt-5.2",
            temperature=0.0,
            stream=True,
            max_tokens=50,
            context=context,
            response_metadata=meta,
        )

        content = ""
        async for chunk in stream:
            if hasattr(chunk, "choices") and chunk.choices:
                delta_content = getattr(chunk.choices[0].delta, "content", None)
                if delta_content:
                    content += delta_content

        assert content.strip(), "Expected non-empty content from OpenAI"
        assert "response_id" in meta, "Expected response_id in metadata"

    @pytest.mark.asyncio
    async def test_tool_call_round_trip(self):
        """Verify tool calls come through the stream adapter correctly."""
        _skip_no_key("OPENAI_API_KEY")
        service = LiteLLMService()
        meta: dict = {}
        context = ExecutionContext(call_id="integ_tool")

        tools = [
            {
                "type": "function",
                "name": "get_weather",
                "description": "Get weather for a city",
                "parameters": {
                    "type": "object",
                    "properties": {"city": {"type": "string", "description": "City name"}},
                    "required": ["city"],
                    "additionalProperties": False,
                },
                "strict": True,
            }
        ]

        stream = await service.create_response(
            messages=[{"role": "user", "content": "What is the weather in London?"}],
            model="openai/gpt-5.2",
            temperature=0.0,
            stream=True,
            tools=tools,
            context=context,
            response_metadata=meta,
        )

        tool_calls = []
        async for chunk in stream:
            if hasattr(chunk, "choices") and chunk.choices:
                tc = getattr(chunk.choices[0].delta, "tool_calls", None)
                if tc:
                    tool_calls.extend(tc)

        assert len(tool_calls) >= 1, "Expected at least one tool call"
        assert any(tc.function.name == "get_weather" for tc in tool_calls), "Expected get_weather tool call"


class TestAnthropicBridgeIntegration:
    @pytest.mark.asyncio
    async def test_anthropic_streaming_through_bridge(self):
        """Verify Anthropic works through aresponses() bridge with response_id."""
        _skip_no_key("ANTHROPIC_API_KEY")
        service = LiteLLMService()
        meta: dict = {}
        context = ExecutionContext(call_id="integ_anthropic")

        stream = await service.create_response(
            messages=[{"role": "user", "content": "Say hello."}],
            model="anthropic/claude-sonnet-4-20250514",
            temperature=0.7,
            stream=True,
            max_tokens=20,
            context=context,
            response_metadata=meta,
        )

        content = ""
        async for chunk in stream:
            if hasattr(chunk, "choices") and chunk.choices:
                delta_content = getattr(chunk.choices[0].delta, "content", None)
                if delta_content:
                    content += delta_content

        assert content.strip(), "Expected non-empty content from Anthropic"
        assert "response_id" in meta, "Bridge should produce a response_id"


class TestGeminiBridgeIntegration:
    @pytest.mark.asyncio
    async def test_gemini_streaming_through_bridge(self):
        """Verify Gemini works through aresponses() bridge."""
        _skip_no_key("GEMINI_API_KEY")
        service = LiteLLMService()
        meta: dict = {}
        context = ExecutionContext(call_id="integ_gemini")

        stream = await service.create_response(
            messages=[{"role": "user", "content": "Say hello."}],
            model="gemini/gemini-2.5-flash",
            temperature=0.7,
            stream=True,
            max_tokens=20,
            context=context,
            response_metadata=meta,
        )

        content = ""
        async for chunk in stream:
            if hasattr(chunk, "choices") and chunk.choices:
                delta_content = getattr(chunk.choices[0].delta, "content", None)
                if delta_content:
                    content += delta_content

        assert content.strip(), "Expected non-empty content from Gemini"
