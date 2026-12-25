"""Encoded native request receipts precede each distinct provider attempt, without credentials or pixels."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from agentflow_core.file_inputs.attachment_images import image_parts_as_references
from agentflow_core.llm.billing import dispatch_admission, usage_recording
from agentflow_core.llm.litellm_service import LiteLLMService
from agentflow_core.llm.reasoning import reasoning_provenance
from agentflow_core.model_requests.provider_request import provider_request_snapshot
from agentflow_core.tenant_models import tenant_llm_service
from agentflow_core.tenant_models.model_settings import SUPPORTED_PROVIDER_IDS
from tests.fixtures.bedrock_events import bedrock_event_frame
from tests.fixtures.fake_llm import FakeTenantLLMService


@pytest.mark.parametrize(
    "model",
    [
        "anthropic/claude-sonnet-4-6",
        "bedrock/anthropic.claude-sonnet-5-5",
        "openrouter/openai/gpt-5.4",
    ],
)
@pytest.mark.parametrize("stream", [True, False], ids=["stream-retry", "completion"])
async def test_each_native_attempt_captures_the_encoded_body_before_sending(model, stream, monkeypatch):
    await exercise_native_request_provenance(model, monkeypatch, stream=stream)


async def exercise_native_request_provenance(model, monkeypatch, *, persist=None, stream=True, on_snapshot=None):

    receipts, wire, admitted = [], [], []
    requested_model = "openai/gpt-5.4-mini" if not stream else model
    original_admit = dispatch_admission.arm_provider_dispatch_accounting

    async def admit(**kwargs):
        assert (kwargs["requested_model_name"], kwargs["resolved_model_name"]) == (requested_model, model)
        admitted.append(kwargs["usage_event_key"])
        return await original_admit(**kwargs)

    monkeypatch.setattr(dispatch_admission, "arm_provider_dispatch_accounting", admit)
    pixel = "dW5pcXVlLXByaXZhdGUtcGl4ZWxz"
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Describe"},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{pixel}"}},
            ],
        },
    ]
    if not model.startswith("openrouter/"):
        messages += [
            {
                "role": "assistant",
                "content": "",
                "thinking_blocks": [
                    {"type": "thinking", "thinking": "prior reasoning", "signature": "opaque-signed-replay"}
                ],
                "reasoning_provenance": reasoning_provenance(
                    model=model, provider_account="protocol-provider", tools=None
                ),
            }
        ]

    async def record(**kwargs):
        # The capture removes the dispatched request's credentials; record what it stores.
        stored = {**kwargs["params"], "provider_request": provider_request_snapshot(kwargs["provider_request"])}
        receipts.append((kwargs["usage_event_key"], image_parts_as_references(stored)))
        if persist is not None:
            await persist(kwargs)
        if on_snapshot is not None:
            on_snapshot()

    async def transport(request):
        body = json.loads(request.content)
        wire.append(body)
        assert len(receipts) == len(wire), "Snapshot must precede its own network dispatch"
        evidence = receipts[-1][1]
        assert evidence["provider_request_representation"] == "native_http_json_request"
        assert evidence["provider_request"]["method"] == "POST"
        assert evidence["provider_request"]["url"] == str(request.url)
        assert evidence["provider_request"]["body"] == image_parts_as_references(body)
        serialized = json.dumps(evidence)
        assert "private-api-key" not in serialized and pixel not in serialized
        assert "Authorization" not in serialized and "x-api-key" not in serialized
        if not model.startswith("openrouter/"):
            assert "opaque-signed-replay" in serialized
        if not stream:
            if model.startswith("anthropic/"):
                return httpx.Response(
                    200,
                    json={
                        "id": "msg-native",
                        "model": "claude-sonnet-4-6",
                        "content": [{"type": "text", "text": "done"}],
                        "stop_reason": "end_turn",
                        "usage": {"input_tokens": 1, "output_tokens": 1},
                    },
                )
            if model.startswith("bedrock/"):
                return httpx.Response(
                    200,
                    json={
                        "output": {"message": {"role": "assistant", "content": [{"text": "done"}]}},
                        "stopReason": "end_turn",
                        "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2},
                    },
                )
            return httpx.Response(
                200,
                json={
                    "id": "gen-native",
                    "choices": [{"message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2, "cost": 0.01},
                },
            )
        if len(wire) == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        if model.startswith("anthropic/"):
            events = [
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg",
                        "model": "claude-sonnet-4-6",
                        "usage": {"input_tokens": 1, "output_tokens": 0},
                    },
                },
                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "done"}},
                {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}},
                {"type": "message_stop"},
            ]
            return httpx.Response(
                200,
                text="".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events),
                headers={"content-type": "text/event-stream"},
            )
        if model.startswith("bedrock/"):
            return httpx.Response(
                200,
                content=b"".join(
                    bedrock_event_frame(name, data)
                    for name, data in [
                        ("messageStart", {"role": "assistant"}),
                        ("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "done"}}),
                        ("messageStop", {"stopReason": "end_turn"}),
                        ("metadata", {"usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2}}),
                    ]
                ),
            )
        events = [
            {"id": "gen-native", "choices": [{"index": 0, "delta": {"content": "done"}, "finish_reason": None}]},
            {
                "id": "gen-native",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2, "cost": 0.01},
            },
        ]
        return httpx.Response(
            200,
            text="".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n",
            headers={"content-type": "text/event-stream"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        monkeypatch.setattr("agentflow_core.llm.providers.chat.get_shared_http_client", lambda: client)
        monkeypatch.setattr("agentflow_core.request_capture.record_llm_request_snapshot", record)
        # This fixture owns wire/provenance behavior, not execution-charge settlement.
        monkeypatch.setattr(usage_recording, "record_llm_usage_event", AsyncMock())
        tenant_llm = FakeTenantLLMService(
            model=model,
            configured_providers=SUPPORTED_PROVIDER_IDS,
            credentials=SimpleNamespace(
                params={
                    "api_key": "private-api-key",
                    **({"aws_region_name": "us-east-1"} if model.startswith("bedrock/") else {}),
                },
                billing_scope_id="protocol-provider",
                credential_version_id="protocol-credential",
            ),
        )
        monkeypatch.setattr(tenant_llm_service, "get_tenant_llm_service", lambda: tenant_llm)
        service = LiteLLMService()
        metadata = {}
        dispatch = service.create_chat_completion if stream else service.create_response
        output = await dispatch(
            model=requested_model,
            messages=messages,
            stream=stream,
            usage_event_key="native-attempt",
            response_metadata=metadata,
        )
        assert len(tenant_llm.model_calls) == 1
        assert len(tenant_llm.credential_calls) == 1
        if requested_model != model:
            assert metadata["model_fallback"] == {
                "requested_model": requested_model,
                "effective_model": model,
                "fallback_reason": "model_unavailable",
            }
        if stream:
            assert [chunk async for chunk in output]
        else:
            assert output.choices[0].message.content == "done"
    assert [key for key, _ in receipts] == (
        ["native-attempt", "native-attempt:retry:2"] if stream else ["native-attempt"]
    )
    assert admitted == [key for key, _ in receipts]
    if stream and model.startswith("openrouter/"):
        assert wire[0]["user"] != wire[1]["user"]
        assert receipts[0][1]["provider_request"]["body"]["user"] == wire[0]["user"]

    return receipts, wire


async def test_native_capture_rechecks_root_authority_before_http(monkeypatch):
    from agentflow_core.execution_contract import RootTurnAuthorityLost

    captured = False

    def snapshot_finished():
        nonlocal captured
        captured = True

    def check():
        if captured:
            raise RootTurnAuthorityLost("writer expired while recording the request")

    async def must_not_send(*args, **kwargs):
        pytest.fail("The expired root must not reach the HTTP transport")

    monkeypatch.setattr("agentflow_core.database.job_control.root_turn_authority.check_current_root_turn", check)
    monkeypatch.setattr(httpx.AsyncClient, "send", must_not_send)
    with pytest.raises(RootTurnAuthorityLost, match="writer expired"):
        await exercise_native_request_provenance(
            "anthropic/claude-sonnet-4-6", monkeypatch, on_snapshot=snapshot_finished
        )
    assert captured
