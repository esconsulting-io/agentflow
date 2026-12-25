"""Native Anthropic wire, billing, thinking, and stream ownership contracts."""

import asyncio
import json

import httpx
import pytest

from agentflow_core.llm.litellm_service import provider_rejection_proves_no_spend
from agentflow_core.llm.providers.anthropic import AnthropicChatAdapter
from agentflow_core.llm.providers.chat import ChatRequest
from agentflow_core.llm.providers.errors import ProviderRateLimitError, ProviderTransportError, ProviderUnavailableError
from agentflow_core.llm.providers.reasoning import fold_thinking_delta

MODEL = "anthropic/claude-sonnet-4-6"


def _params(**overrides):
    return {
        "model": MODEL,
        "api_key": "test-key",
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": 4096,
        **overrides,
    }


def _wire(events):
    return "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)


async def test_native_anthropic_request_preserves_signed_replay_tools_and_cache_ttls():
    captured = []

    async def transport(request):
        captured.append(json.loads(request.content))
        assert request.headers["x-api-key"] == "test-key"
        assert request.headers["anthropic-beta"] == "prompt-caching-2024-07-31,context-management-2025-06-27"
        return httpx.Response(
            200,
            headers={"request-id": "req_1"},
            json={
                "id": "msg_1",
                "model": "claude-sonnet-4-6",
                "content": [
                    {"type": "thinking", "thinking": "private", "signature": "exact-sig"},
                    {"type": "tool_use", "id": "call_1__thought__opaque", "name": "lookup", "input": {"query": "A"}},
                ],
                "stop_reason": "tool_use",
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 5,
                    "cache_read_input_tokens": 20,
                    "cache_creation_input_tokens": 30,
                    "cache_creation": {"ephemeral_5m_input_tokens": 10, "ephemeral_1h_input_tokens": 20},
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        output = await AnthropicChatAdapter().complete(
            ChatRequest(
                MODEL,
                _params(
                    extra_headers={"Anthropic-Beta": "prompt-caching-2024-07-31"},
                    thinking_history=2,
                    thinking={"type": "adaptive"},
                    output_config={"effort": "high"},
                    messages=[
                        {
                            "role": "system",
                            "content": [
                                {"type": "text", "text": "system", "cache_control": {"type": "ephemeral", "ttl": "1h"}}
                            ],
                        },
                        {
                            "role": "assistant",
                            "content": "",
                            "thinking_blocks": [{"type": "thinking", "thinking": "prior", "signature": "prior-sig"}],
                            "tool_calls": [
                                {"id": "prior", "function": {"name": "lookup", "arguments": '{"query":"A"}'}}
                            ],
                        },
                        {"role": "tool", "tool_call_id": "prior", "content": "found"},
                    ],
                    tools=[
                        {
                            "type": "function",
                            "function": {"name": "lookup", "description": "Find", "parameters": {"type": "object"}},
                            "cache_control": {"type": "ephemeral", "ttl": "5m"},
                        }
                    ],
                    tool_choice="required",
                ),
                client,
            )
        )
        assert client.is_closed is False
    body = captured[0]
    assert body["context_management"] == {
        "edits": [{"type": "clear_thinking_20251015", "keep": {"type": "thinking_turns", "value": 2}}]
    }
    assert body["system"][0]["cache_control"]["ttl"] == "1h"
    assert body["tools"][0]["input_schema"] == {"type": "object"}
    assert body["tools"][0]["cache_control"]["ttl"] == "5m"
    assert body["messages"][0]["content"][0] == {"type": "thinking", "thinking": "prior", "signature": "prior-sig"}
    assert body["messages"][1] == {
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": "prior", "content": [{"type": "text", "text": "found"}]}],
    }
    assert body["tool_choice"] == {"type": "any"}
    assert body["output_config"] == {"effort": "high"}
    assert output.choices[0].message.thinking_blocks == [
        {"type": "thinking", "thinking": "private", "signature": "exact-sig"}
    ]
    assert output.choices[0].message.tool_calls[0].id == "call_1__thought__opaque"
    assert output.choices[0].message.tool_calls[0].function.arguments == '{"query": "A"}'
    assert output.usage["prompt_tokens"] == 60
    assert output.usage["total_tokens"] == 65
    assert output.usage["cache_creation"] == {"ephemeral_5m_input_tokens": 10, "ephemeral_1h_input_tokens": 20}
    assert output.billing_evidence.response_headers["request-id"] == "req_1"


async def test_native_anthropic_stream_replays_signed_thinking_and_emits_arguments_before_terminal_usage():
    events = [
        {
            "type": "message_start",
            "message": {"id": "msg_1", "model": "claude-sonnet-4-6", "usage": {"input_tokens": 7, "output_tokens": 1}},
        },
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "private"}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig"}},
        {"type": "content_block_stop", "index": 0},
        {
            "type": "content_block_start",
            "index": 1,
            "content_block": {"type": "tool_use", "id": "tc_1__thought__opaque", "name": "lookup", "input": {}},
        },
        {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"query":'}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '"A"}'}},
        {"type": "content_block_stop", "index": 1},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "tool_use"},
            "usage": {"output_tokens": 12, "output_tokens_details": {"thinking_tokens": 5}},
        },
        {"type": "message_stop"},
    ]
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, headers={"content-type": "text/event-stream"}, text=_wire(events))
        )
    ) as client:
        stream = await AnthropicChatAdapter().open_stream(ChatRequest(MODEL, _params(), client))
        chunks = [chunk async for chunk in stream]
        await stream.aclose()
        assert client.is_closed is False
    from agentflow_core.agents.agent import Agent

    buffer = {}
    for chunk in chunks:
        Agent.__new__(Agent)._process_tool_call_deltas(chunk.choices[0].delta.tool_calls, buffer)
    assert next(iter(buffer.values()))["id"] == "tc_1__thought__opaque"
    pending, signed = [], []
    for chunk in chunks:
        fold_thinking_delta(chunk.choices[0].delta.thinking_blocks, pending_text=pending, buffer=signed)
    assert signed == [{"type": "thinking", "thinking": "private", "signature": "sig"}]
    arguments = [
        (i, c.choices[0].delta.tool_calls[0].function.arguments)
        for i, c in enumerate(chunks)
        if c.choices[0].delta.tool_calls
    ]
    assert "".join(value or "" for _, value in arguments) == '{"query":"A"}'
    assert max(i for i, _ in arguments) < next(
        i for i, c in enumerate(chunks) if c.choices[0].finish_reason is not None
    )
    assert chunks[-1].usage["prompt_tokens"] == 7
    assert chunks[-1].usage["completion_tokens"] == 12
    from agentflow_core.llm.litellm_service import LiteLLMService

    service = LiteLLMService.__new__(LiteLLMService)
    accounted = await service._extract_stream_usage_tokens(
        response_metadata={},
        last_chunk_usage=chunks[-1].usage,
        messages=[],
        collected_content=[],
        collected_reasoning=[],
        tool_call_slots={},
        model=MODEL,
        completed=True,
        tenant_id=None,
    )
    assert accounted.input_tokens == 7
    assert accounted.output_tokens == 12
    assert accounted.reasoning_tokens == 5
    assert accounted.provider_reported is True


@pytest.mark.parametrize("accepted", [False, True])
async def test_http_rejection_and_accepted_stream_failure_have_distinct_spend_evidence(accepted):
    response = (
        httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=_wire([{"type": "error", "error": {"type": "overloaded_error"}}]),
        )
        if accepted
        else httpx.Response(429, headers={"retry-after": "2"}, json={"error": "rate limited"})
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        with pytest.raises(ProviderUnavailableError if accepted else ProviderRateLimitError) as caught:
            stream = await AnthropicChatAdapter().open_stream(ChatRequest(MODEL, _params(), client))
            try:
                await anext(stream)
            finally:
                await stream.aclose()
    assert provider_rejection_proves_no_spend(caught.value) is (not accepted)
    if not accepted:
        assert caught.value.retry_after == 2


async def test_missing_anthropic_terminal_event_is_not_success():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, headers={"content-type": "text/event-stream"}, text="")
        )
    ) as client:
        stream = await AnthropicChatAdapter().open_stream(ChatRequest(MODEL, _params(), client))
        try:
            with pytest.raises(ProviderTransportError, match="before message_stop"):
                await anext(stream)
        finally:
            await stream.aclose()


async def test_native_anthropic_cancelled_read_closes_response_and_keeps_shared_client():
    entered = asyncio.Event()
    closed = asyncio.Event()

    class PendingBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            entered.set()
            await asyncio.Event().wait()
            yield b"unreachable"

        async def aclose(self):
            closed.set()

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=PendingBody())
        )
    ) as client:
        stream = await AnthropicChatAdapter().open_stream(ChatRequest(MODEL, _params(), client))
        read = asyncio.create_task(anext(stream))
        await entered.wait()
        read.cancel()
        with pytest.raises(asyncio.CancelledError):
            await read
        await stream.aclose()
        assert closed.is_set()
        assert client.is_closed is False


async def test_terminal_message_closes_native_stream_without_waiting_for_http_eof():
    closed = asyncio.Event()

    class TerminalBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield _wire(
                [
                    {
                        "type": "message_start",
                        "message": {
                            "id": "msg_terminal",
                            "model": "claude-sonnet-4-6",
                            "usage": {"input_tokens": 1, "output_tokens": 1},
                        },
                    },
                    {"type": "message_stop"},
                ]
            ).encode()
            await asyncio.Event().wait()

        async def aclose(self):
            closed.set()

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=TerminalBody(),
            )
        )
    ) as client:
        stream = await AnthropicChatAdapter().open_stream(ChatRequest(MODEL, _params(), client))

        async def consume():
            return [chunk async for chunk in stream]

        chunks = await asyncio.wait_for(consume(), 2)
        assert chunks[-1].id == "msg_terminal"
        assert closed.is_set()
        assert client.is_closed is False


@pytest.mark.parametrize(
    "api_base", [None, "https://explicit.test", "https://explicit.test/v1", "https://explicit.test/v1/messages"]
)
async def test_native_anthropic_preserves_endpoint_environment_and_explicit_precedence(monkeypatch, api_base):
    monkeypatch.setenv("ANTHROPIC_API_BASE", "https://configured.test")
    requests = []

    async def transport(request):
        requests.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "id": "msg_endpoint",
                "model": "claude-sonnet-4-6",
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        )

    parameters = _params()
    if api_base is not None:
        parameters["api_base"] = api_base
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        output = await AnthropicChatAdapter().complete(ChatRequest(MODEL, parameters, client))
    assert output.choices[0].message.content == "ok"
    expected_host = "explicit.test" if api_base is not None else "configured.test"
    assert requests == [f"https://{expected_host}/v1/messages"]


async def test_explicit_token_count_uses_native_encoder_and_never_generates():
    from agentflow_core.llm.providers.anthropic import anthropic_request_body

    parameters = _params(
        messages=[
            {"role": "system", "content": "Scoped company context"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Review this"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,aGVsbG8="}},
                ],
            },
        ],
        tools=[
            {"type": "function", "function": {"name": "lookup", "parameters": {"type": "object", "properties": {}}}}
        ],
    )
    calls = []

    async def transport(request):
        calls.append(request)
        assert request.url.path == "/v1/messages/count_tokens"
        assert request.headers["x-api-key"] == "test-key"
        body = json.loads(request.content)
        generation = anthropic_request_body(ChatRequest(MODEL, parameters), stream=False)
        assert body == {key: value for key, value in generation.items() if key not in {"max_tokens", "stream"}}
        return httpx.Response(200, json={"input_tokens": 214})

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        adapter = AnthropicChatAdapter()
        assert await adapter.count_input_tokens(ChatRequest(MODEL, parameters, client=client)) == 214
        assert len(calls) == 1
        assert not client.is_closed


@pytest.mark.parametrize("outcome", ["url_image", "malformed", "rate_limit"])
async def test_explicit_token_count_refuses_unsupported_media_and_does_not_retry(outcome):
    from agentflow_core.llm.providers.errors import ProviderRequestNotSent

    calls = []

    async def transport(request):
        calls.append(request)
        if outcome == "rate_limit":
            return httpx.Response(429, headers={"retry-after": "60"}, json={"error": {"message": "slow down"}})
        return httpx.Response(200, json={"input_tokens": True})

    parameters = _params()
    if outcome == "url_image":
        parameters["messages"] = [
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://example.com/image.png"}}]}
        ]
    expected = (
        ProviderRequestNotSent
        if outcome == "url_image"
        else ProviderRateLimitError
        if outcome == "rate_limit"
        else ProviderTransportError
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        with pytest.raises(expected):
            await AnthropicChatAdapter().count_input_tokens(ChatRequest(MODEL, parameters, client=client))
        assert len(calls) == (0 if outcome == "url_image" else 1)
        assert not client.is_closed
