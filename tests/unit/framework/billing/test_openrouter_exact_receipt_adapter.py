"""Native HTTP boundary for paid chat, including charges reported after finish_reason."""

from dataclasses import replace
from decimal import Decimal
import json

import httpx
import pytest

from agentflow_core.app.endpoints.evals import _EvaluationChatFailure, _require_completed_evaluation_chat
from agentflow_core.llm.billing.provider_receipts import InvalidProviderCostReceiptError, provider_cost_receipt
from agentflow_core.llm.litellm_service import provider_rejection_proves_no_spend
from agentflow_core.llm.provider_stream import _prime_async_stream
from agentflow_core.llm.providers.chat import ChatRequest
from agentflow_core.llm.providers.errors import ProviderRateLimitError, ProviderRequestNotSent, ProviderTransportError
from agentflow_core.llm.providers.openrouter import OpenRouterChatAdapter
from agentflow_core.llm.providers.selection import chat_adapter_for_model

_MODEL = "openrouter/openai/gpt-test"
_AMOUNT = "0.00012345678901234567890123456789"


def _request(client):
    return ChatRequest(
        _MODEL,
        {
            "api_key": "test-key",
            "user": "attempt-42",
            "messages": [{"role": "user", "content": "hello"}],
            "extra_body": {"provider": {"require_parameters": True}},
        },
        client=client,
    )


def _receipt(output):
    return provider_cost_receipt(requested_model_name=_MODEL, result=output, usage=output.usage)


async def test_completed_chat_preserves_exact_charge_and_sends_only_provider_fields():
    def respond(request):
        assert str(request.url) == "https://openrouter.ai/api/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer test-key"
        assert request.headers["HTTP-Referer"] == "https://fixture.invalid"
        assert json.loads(request.content) == {
            "user": "attempt-42",
            "model": "openai/gpt-test",
            "stream": False,
            "usage": {"include": True},
            "messages": [{"role": "user", "content": "hello"}],
            "provider": {"require_parameters": True},
        }
        return httpx.Response(
            200, content='{"id":"gen-42","choices":[{"message":{"content":"answer"}}],"usage":{"cost":' + _AMOUNT + "}}"
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        request = _request(client)
        request = replace(
            request, parameters={**request.parameters, "extra_headers": {"HTTP-Referer": "https://fixture.invalid"}}
        )
        output = await chat_adapter_for_model(_MODEL).complete(request)
    assert output.choices[0].message.content == "answer"
    assert _receipt(output).total_cost_usd == Decimal(_AMOUNT)
    assert _receipt(output).reference == "gen-42"


async def test_stream_carries_tool_reasoning_and_post_finish_exact_receipt():
    data = [
        ": keepalive",
        'data: {"choices":[{"delta":{"reasoning":"think"}}]}',
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
        '"function":{"name":"lookup","arguments":"{}"}}]},"finish_reason":"tool_calls"}]}',
        'data: {"id":"gen-42","choices":[],"usage":{"cost":' + _AMOUNT + "}}",
        "data: [DONE]",
    ]
    response = httpx.Response(
        200, headers={"Content-Type": "text/event-stream", "x-request-id": "req-42"}, text="\n\n".join(data) + "\n\n"
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        stream = await OpenRouterChatAdapter().open_stream(_request(client))
        chunks = [chunk async for chunk in stream]
    assert chunks[0].choices[0].delta.reasoning_content == "think"
    assert chunks[1].choices[0].delta.tool_calls[0].function.name == "lookup"
    assert _receipt(chunks[-1]).total_cost_usd == Decimal(_AMOUNT)
    assert chunks[-1].billing_evidence.response_headers == {"x-request-id": "req-42"}


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (None, "stream was interrupted"),
        ("", "ended without a completion marker"),
        ('data: {"error":{"code":429,"message":"private"}}\n\n', "reported an error during generation"),
        ("data: {broken\n\n", "invalid stream event"),
        pytest.param(
            "data: "
            + json.dumps(
                {
                    "choices": [
                        {
                            "delta": {
                                "reasoning_details": [{"type": "reasoning.encrypted", "data": {"invalid": "object"}}]
                            }
                        }
                    ]
                }
            )
            + "\n\n",
            "invalid stream event",
            id="malformed-reasoning",
        ),
    ],
)
async def test_accepted_stream_failure_never_proves_no_spend(body, reason):
    async def events():
        if body is None:
            yield b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
            raise httpx.ReadError("disconnect")
        yield body.encode()

    response = httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=events())
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        stream = await OpenRouterChatAdapter().open_stream(_request(client))
        with pytest.raises(ProviderTransportError) as raised:
            async for _ in await _prime_async_stream(stream, provider_accepted=True):
                pass
    assert response.is_closed
    assert not provider_rejection_proves_no_spend(raised.value)
    error = {"error_type": type(raised.value).__name__, "error_message": "private"}
    with pytest.raises(_EvaluationChatFailure, match=reason) as failure:
        _require_completed_evaluation_chat({"run_status": "failed", "error": error}, role="judge")
    assert failure.value.error_category == "charge_unknown"
    assert "private" not in str(failure.value)


async def test_rejected_http_response_retains_no_spend_evidence():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(429, headers={"Retry-After": "15"}))
    ) as client:
        with pytest.raises(ProviderRateLimitError) as raised:
            await OpenRouterChatAdapter().open_stream(_request(client))
    assert raised.value.retry_after == 15
    assert provider_rejection_proves_no_spend(raised.value)


@pytest.mark.parametrize("cost", ['"not-a-number"', "-0.01", "true", "null", "NaN"])
async def test_present_invalid_charge_is_never_inferred_from_tokens(cost):
    response = httpx.Response(
        200, content='{"choices":[{"message":{"content":"answer"}}],"usage":{"cost":' + cost + "}}"
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        with pytest.raises(InvalidProviderCostReceiptError, match="usage.cost"):
            await OpenRouterChatAdapter().complete(_request(client))


@pytest.mark.parametrize(
    "parameters",
    [
        {"top_k": 8},
        {"extra_body": {"tools": []}},
        pytest.param(
            {
                "messages": [
                    {"role": "assistant", "thinking_blocks": [{"type": "thinking", "signature": "wrong-protocol"}]}
                ]
            },
            id="invalid-replay",
        ),
    ],
)
async def test_openrouter_rejects_unmapped_or_shadowed_controls_before_sending(parameters):
    def unexpected_send(_request):
        pytest.fail("Unreviewed generation control reached provider")

    async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected_send)) as client:
        request = _request(client)
        with pytest.raises(ProviderRequestNotSent) as rejected:
            await OpenRouterChatAdapter().complete(replace(request, parameters={**request.parameters, **parameters}))
        assert provider_rejection_proves_no_spend(rejected.value)


@pytest.mark.parametrize(
    "details",
    [
        [],
        [
            {"type": "reasoning.summary", "summary": "First", "index": 0},
            {"type": "reasoning.summary", "summary": "Separate", "index": 1},
            {"type": "reasoning.text", "text": "", "signature": "signed-empty", "index": 2},
            {"type": "reasoning.encrypted", "id": "opaque", "data": "exact-encrypted", "index": 3},
        ],
    ],
    ids=["empty-sequence", "distinct-complete-blocks"],
)
async def test_non_stream_reasoning_details_round_trip_verbatim_without_stream_fragment_merging(details):
    calls = []

    def transport(request):
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 2:
            assert body["messages"][-1] == {"role": "assistant", "content": "answer", "reasoning_details": details}
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "answer", "reasoning_details": details},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"cost": 0.0001},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        adapter = OpenRouterChatAdapter()
        request = _request(client)
        output = await adapter.complete(request)
        assert output.choices[0].message.thinking_blocks == details
        replay = {
            "role": "assistant",
            "content": "answer",
            "thinking_blocks": output.choices[0].message.thinking_blocks,
        }
        await adapter.complete(replace(request, parameters={**request.parameters, "messages": [replay]}))
    assert len(calls) == 2
