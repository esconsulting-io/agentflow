"""Converse contracts cross the real HTTPX transport, signing and AWS event framing boundaries."""

from datetime import datetime, timezone
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from agentflow_core.billing.provider_billing_identity import platform_billing_identity
from agentflow_core.llm.providers.bedrock import BedrockChatAdapter
from agentflow_core.llm.providers.chat import ChatRequest
from agentflow_core.llm.providers.errors import ProviderConnectionError, ProviderRateLimitError, ProviderTransportError
from agentflow_core.llm.providers.selection import chat_adapter_for_model
from tests.fixtures.bedrock_events import bedrock_event_frame as _frame

_MODEL = "bedrock/us.anthropic.claude-fixture-v1:0"
_RAW_USAGE = {
    "inputTokens": 3,
    "outputTokens": 7,
    "totalTokens": 10,
    "cacheReadInputTokens": 11,
    "cacheWriteInputTokens": 17,
    "cacheDetails": [{"ttl": "5m", "inputTokens": 5}, {"ttl": "1h", "inputTokens": 12}],
}


def _request(client, **overrides):
    return ChatRequest(
        _MODEL,
        {
            "messages": [{"role": "user", "content": "Synthetic fixture"}],
            "aws_region_name": "us-east-1",
            "api_key": "fictional-bearer",
            **overrides,
        },
        client,
    )


def _response():
    return {
        "output": {
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "reasoningContent": {
                            "reasoningText": {"text": "Synthetic reasoning", "signature": "signed-fixture"}
                        }
                    },
                    {"text": "Ready"},
                    {"toolUse": {"toolUseId": "tool-1", "name": "lookup", "input": {"id": 2}}},
                ],
            }
        },
        "stopReason": "tool_use",
        "usage": _RAW_USAGE,
        "serviceTier": {"type": "priority"},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", ["bearer", "iam"])
async def test_converse_sends_exact_auth_region_model_media_tools_thinking_and_cache(auth, monkeypatch):
    monkeypatch.setattr("botocore.auth.get_current_datetime", lambda: datetime(2026, 11, 28, tzinfo=timezone.utc))
    seen = []

    async def handle(request):
        seen.append(request)
        return httpx.Response(200, json=_response(), headers={"x-amzn-requestid": "aws-receipt-1"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        params = {
            "messages": [
                {
                    "role": "system",
                    "content": [
                        {
                            "type": "text",
                            "text": "Fixture instructions",
                            "cache_control": {"type": "ephemeral", "ttl": "1h"},
                        }
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64,aGVsbG8="}},
                        {"document": {"format": "pdf", "name": "Fixture", "source": {"bytes": "cGRm"}}},
                    ],
                },
                {
                    "role": "assistant",
                    "content": None,
                    "thinking_blocks": [
                        {"type": "thinking", "thinking": "Signed prior reasoning", "signature": "prior-signature"}
                    ],
                    "tool_calls": [
                        {
                            "id": "prior-call",
                            "type": "function",
                            "function": {"name": "lookup", "arguments": '{"id":1}'},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "prior-call", "content": "Result"},
            ],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "lookup",
                        "description": "Lookup",
                        "strict": True,
                        "parameters": {"type": "object", "properties": {"id": {"type": "integer"}}},
                    },
                    "cache_control": {"type": "ephemeral", "ttl": "5m"},
                }
            ],
            "tool_choice": {"type": "function", "function": {"name": "lookup"}},
            "max_tokens": 4096,
            "thinking": {"type": "enabled", "budget_tokens": 2048},
            "service_tier": "priority",
            "top_k": 10,
            "response_format": {"type": "json_schema", "json_schema": {"name": "answer", "schema": {"type": "object"}}},
        }
        if auth == "iam":
            params.update(
                api_key=None,
                aws_access_key_id="FIXTUREACCESS",
                aws_secret_access_key="fictional-secret",
                aws_session_token="fictional-session",
            )
        result = await BedrockChatAdapter().complete(_request(client, **params))
        assert client.is_closed is False
    sent = seen[0]
    assert sent.url.host == "bedrock-runtime.us-east-1.amazonaws.com"
    assert sent.url.raw_path == b"/model/us.anthropic.claude-fixture-v1%3A0/converse"
    if auth == "bearer":
        assert sent.headers["authorization"] == "Bearer fictional-bearer"
    else:
        assert sent.headers["authorization"].startswith(
            "AWS4-HMAC-SHA256 Credential=FIXTUREACCESS/20261128/us-east-1/bedrock/aws4_request"
        )
        assert sent.headers["x-amz-security-token"] == "fictional-session"
    payload = json.loads(sent.content)
    assert payload["system"] == [{"text": "Fixture instructions"}, {"cachePoint": {"type": "default", "ttl": "1h"}}]
    assert payload["messages"][0]["content"] == [
        {"image": {"format": "png", "source": {"bytes": "aGVsbG8="}}},
        {"document": {"format": "pdf", "name": "Fixture", "source": {"bytes": "cGRm"}}},
    ]
    assert payload["messages"][1]["content"][0] == {
        "reasoningContent": {"reasoningText": {"text": "Signed prior reasoning", "signature": "prior-signature"}}
    }
    assert payload["messages"][2] == {
        "role": "user",
        "content": [{"toolResult": {"toolUseId": "prior-call", "content": [{"text": "Result"}]}}],
    }
    assert payload["toolConfig"]["toolChoice"] == {"tool": {"name": "lookup"}}
    assert payload["toolConfig"]["tools"][-1] == {"cachePoint": {"type": "default", "ttl": "5m"}}
    assert payload["additionalModelRequestFields"] == {
        "thinking": {"type": "enabled", "budget_tokens": 2048},
        "top_k": 10,
    }
    assert payload["outputConfig"]["textFormat"]["structure"]["jsonSchema"] == {
        "name": "answer",
        "schema": '{"type": "object"}',
    }
    assert result.choices[0].finish_reason == "tool_calls"
    assert result.choices[0].message.reasoning_content == "Synthetic reasoning"
    assert result.choices[0].message.thinking_blocks == [
        {"type": "thinking", "thinking": "Synthetic reasoning", "signature": "signed-fixture"}
    ]
    assert result.choices[0].message.tool_calls[0].function.arguments == '{"id":2}'
    assert result.usage["prompt_tokens"] == 31
    assert result.usage["cache_details"] == _RAW_USAGE["cacheDetails"]
    assert result.billing_evidence.original_usage == _RAW_USAGE
    assert result.billing_evidence.response_headers["x-amzn-requestid"] == "aws-receipt-1"
    assert result.id == "aws-receipt-1"
    assert result.service_tier == "priority"


async def test_non_claude_bedrock_chat_uses_converse_and_preserves_provider_metering():
    model = "bedrock/amazon.nova-pro-v1:0"

    def provider(request):
        assert request.url.path == "/model/amazon.nova-pro-v1:0/converse"
        payload = _response()
        payload["output"]["message"]["content"] = [
            {"reasoningContent": {"reasoningText": {"text": "Unsigned reasoning"}}},
            {"text": "Ready"},
        ]
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        req = _request(client)
        result = await chat_adapter_for_model(model).complete(ChatRequest(model, req.parameters, client))
    assert result.choices[0].message.content == "Ready"
    assert result.choices[0].message.reasoning_content == "Unsigned reasoning"
    assert result.billing_evidence.original_usage == _RAW_USAGE


class _Bytes(httpx.AsyncByteStream):
    def __init__(self, content):
        self.content, self.closed = content, False

    async def __aiter__(self):
        for start in range(0, len(self.content), 13):
            yield self.content[start : start + 13]

    async def aclose(self):
        self.closed = True


@pytest.mark.asyncio
async def test_stream_preserves_signed_thinking_tool_fragments_and_final_exact_usage():
    events = [
        ("messageStart", {"role": "assistant"}),
        ("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"reasoningContent": {"text": "Think"}}}),
        ("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"reasoningContent": {"signature": "sig"}}}),
        (
            "contentBlockStart",
            {"contentBlockIndex": 1, "start": {"toolUse": {"toolUseId": "call-1", "name": "lookup"}}},
        ),
        ("contentBlockDelta", {"contentBlockIndex": 1, "delta": {"toolUse": {"input": '{"id":'}}}),
        ("contentBlockDelta", {"contentBlockIndex": 1, "delta": {"toolUse": {"input": "2}"}}}),
        ("contentBlockStop", {"contentBlockIndex": 1}),
        ("messageStop", {"stopReason": "tool_use"}),
        ("metadata", {"usage": _RAW_USAGE, "serviceTier": {"type": "priority"}}),
    ]
    body = _Bytes(b"".join(_frame(name, value) for name, value in events))
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=body))) as client:
        stream = await BedrockChatAdapter().open_stream(_request(client))
        chunks = [chunk async for chunk in stream]
        assert body.closed is True
        assert client.is_closed is False
    assert chunks[1].choices[0].delta.reasoning_content == "Think"
    assert chunks[2].choices[0].delta.thinking_blocks == [{"type": "thinking", "thinking": "", "signature": "sig"}]
    assert chunks[3].choices[0].delta.tool_calls[0].id == "call-1"
    assert "".join(chunk.choices[0].delta.tool_calls[0].function.arguments for chunk in chunks[4:6]) == '{"id":2}'
    assert chunks[-2].choices[0].finish_reason == "tool_calls"
    assert chunks[-1].usage["prompt_tokens"] == 31
    assert chunks[-1].usage["cache_details"] == _RAW_USAGE["cacheDetails"]
    assert chunks[-1].billing_evidence.original_usage == _RAW_USAGE
    assert chunks[-1].service_tier == "priority"

    from agentflow_core.llm.litellm_service import LiteLLMService

    usage = await LiteLLMService.__new__(LiteLLMService)._extract_stream_usage_tokens(
        response_metadata={},
        last_chunk_usage=chunks[-1].usage,
        messages=[],
        collected_content=[],
        collected_reasoning=[],
        tool_call_slots={},
        model=_MODEL,
        completed=True,
        tenant_id=None,
    )
    assert (usage.input_tokens, usage.output_tokens, usage.cache_read_tokens, usage.cache_creation_tokens) == (
        31,
        7,
        11,
        17,
    )
    assert (usage.cache_write_5m_tokens, usage.cache_write_1h_tokens, usage.provider_reported) == (5, 12, True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["http_rejection", "accepted_error", "missing_receipt", "checksum", "duplicate_receipt"]
)
async def test_stream_errors_preserve_rejection_vs_accepted_ambiguity_and_close(failure):
    data = _frame("throttlingException", {"message": "synthetic rejection"}, message_type="exception")
    if failure == "missing_receipt":
        data = _frame("messageStart", {"role": "assistant"})
    elif failure == "checksum":
        data = data[:-1] + bytes([data[-1] ^ 1])
    elif failure == "duplicate_receipt":
        data = _frame("messageStop", {"stopReason": "end_turn"}) + _frame("metadata", {"usage": _RAW_USAGE}) * 2
    body = _Bytes(data)
    status = 429 if failure == "http_rejection" else 200
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(status, stream=body))
    ) as client:
        if failure == "http_rejection":
            with pytest.raises(ProviderRateLimitError) as error:
                await BedrockChatAdapter().open_stream(_request(client))
            assert isinstance(error.value.__cause__, httpx.HTTPStatusError)
        else:
            stream = await BedrockChatAdapter().open_stream(_request(client))
            expected = (
                ProviderRateLimitError
                if failure == "accepted_error"
                else ProviderConnectionError
                if failure == "missing_receipt"
                else ProviderTransportError
            )
            with pytest.raises(expected) as error:
                _ = [chunk async for chunk in stream]
            assert not isinstance(error.value.__cause__, httpx.HTTPStatusError)
        assert body.closed is True
        assert client.is_closed is False


@pytest.mark.asyncio
async def test_closing_unconsumed_stream_releases_http_response_and_keeps_shared_client():
    body = _Bytes(b"")
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=body))) as client:
        stream = await BedrockChatAdapter().open_stream(_request(client))
        await stream.aclose()
        assert body.closed is True
        assert client.is_closed is False


@pytest.mark.asyncio
async def test_platform_billing_identity_and_dispatch_use_identical_frozen_aws_credentials(monkeypatch):
    from agentflow_core.tenant_models import tenant_llm_service

    components = {
        "auth_mode": "aws_default_chain",
        "aws_region": "us-east-1",
        "aws_account_id": "000000000001",
        "aws_principal_arn": "arn:aws:sts::000000000001:assumed-role/Fixture/session",
        "aws_principal_user_id": "role:session",
        "aws_access_key_id": "FIXTUREFROZEN",
        "aws_secret_access_key": "fixture-frozen-secret",
        "aws_session_token": "fixture-frozen-session",
    }
    resolve = AsyncMock(return_value=components)
    service = tenant_llm_service.TenantLLMService()
    monkeypatch.setattr(service, "_get_platform_api_key", AsyncMock(return_value=None))
    monkeypatch.setattr(service, "_platform_bedrock_credential_components", resolve)
    monkeypatch.setattr(tenant_llm_service, "resolve_effective_platform_bedrock_region", lambda: "us-east-1")
    resolved = await service.resolve_litellm_credentials("tenant-a", _MODEL, credential_mode="platform")
    expected = platform_billing_identity(tenant_id="tenant-a", provider="bedrock", credential_components=components)
    assert resolved.credential_version_id == expected.credential_version_id
    resolve.assert_awaited_once_with(api_key=None, region="us-east-1")
    sent = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: (sent.append(request), httpx.Response(200, json=_response()))[1])
    ) as client:
        await BedrockChatAdapter().complete(
            ChatRequest(_MODEL, {"messages": [{"role": "user", "content": "Fixture"}], **resolved.params}, client)
        )
    assert "Credential=FIXTUREFROZEN/" in sent[0].headers["authorization"]
    assert sent[0].headers["x-amz-security-token"] == components["aws_session_token"]


@pytest.mark.asyncio
async def test_cancelling_a_read_closes_the_accepted_stream_without_closing_shared_pool():
    import asyncio

    waiting = asyncio.Event()

    class HeldBody(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            yield _frame("messageStart", {"role": "assistant"})
            waiting.set()
            await asyncio.Event().wait()

        async def aclose(self):
            self.closed = True

    body = HeldBody()
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=body))) as client:
        stream = await BedrockChatAdapter().open_stream(_request(client))
        assert (await anext(stream)).choices[0].delta.role == "assistant"
        pending = asyncio.create_task(anext(stream))
        await waiting.wait()
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert body.closed is True
        assert client.is_closed is False


@pytest.mark.asyncio
@pytest.mark.parametrize("defect", ["boolean_counter", "ttl_mismatch", "duplicate_ttl"])
async def test_complete_refuses_malformed_billing_counters_and_cache_ttl_receipts(defect):
    from copy import deepcopy

    response = deepcopy(_response())
    if defect == "boolean_counter":
        response["usage"]["outputTokens"] = True
        match = "outputTokens must be a non-negative integer"
    elif defect == "ttl_mismatch":
        response["usage"]["cacheWriteInputTokens"] = 16
        match = "cacheDetails do not reconcile"
    else:
        response["usage"]["cacheDetails"][1]["ttl"] = "5m"
        match = "invalid or duplicate TTL"
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=response))) as client:
        with pytest.raises(ProviderTransportError, match=match):
            await BedrockChatAdapter().complete(_request(client))
