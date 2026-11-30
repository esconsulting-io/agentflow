"""Gemini thought-signature round-trip.

Google's Gemini reasoning models attach ``thoughtSignature`` tokens to
function-call parts; subsequent requests in a multi-turn function-calling
loop must return each signature with its assistant function call (gemini-3
validates them — LiteLLM substitutes a dummy "skip validator" signature when
one is missing, which keeps requests legal but discards reasoning context).

LiteLLM (1.84.0) surfaces signatures by embedding them into chat-completion
tool call ids (``call_<uuid>__thought__<base64>``) on both streamed deltas
and non-stream messages. The Gemini transport adapter splits it at capture —
the raw id would overflow the 255-char ``conversation_parts.call_id`` column
— and carries it on the tool call's
``provider_specific_fields.thought_signature``, the input field LiteLLM
reads first when folding signatures back into Gemini ``functionCall`` parts.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from framework.agents.agent import Agent
from framework.llm.capacity import ProviderCapacity
from framework.llm.litellm_service import (
    LiteLLMService,
)
from framework.llm.providers.chat import ChatRequest, FunctionCall, ToolCall
from framework.llm.providers.gemini import tool_calls_without_thought_signatures
from framework.llm.providers.litellm_transport import LiteLLMChatAdapter

SIGNATURE = "EsoBCkgIDhABGAIiP2J"
ENCODED_ID = f"call_abc123__thought__{SIGNATURE}"


@pytest.mark.parametrize("stream", [False, True], ids=["complete", "stream"])
@pytest.mark.parametrize(
    "model,google",
    [
        ("gemini/gemini-3.5-flash", True),
        ("vertex_ai/gemini-3.5-flash", True),
        ("openai/gpt-5.4", False),
        ("vertex_ai/meta/llama", False),
    ],
)
async def test_adapter_decodes_only_google_signatures_and_agent_preserves_tool_identity(
    model, google, stream, monkeypatch
):
    from litellm.types.utils import ChatCompletionMessageToolCall, Choices, Message, ModelResponse

    original = ChatCompletionMessageToolCall(
        id=ENCODED_ID,
        type="function",
        function={"name": "get_weather", "arguments": '{"city":"Boston"}'},
    )
    response = ModelResponse(choices=[Choices(message=Message(content="", tool_calls=[original]))])
    if stream:
        response = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        tool_calls=[
                            SimpleNamespace(id=ENCODED_ID, index=0, type="function", function=original.function),
                            SimpleNamespace(
                                id="call_second__thought__second_sig",
                                index=1,
                                type="function",
                                function=original.function,
                                provider_specific_fields={"thought_signature": "explicit", "other": "keep"},
                            ),
                        ]
                    )
                )
            ]
        )

        async def chunks():
            yield response
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            tool_calls=[
                                SimpleNamespace(index=0, function=SimpleNamespace(name=None, arguments=" ")),
                            ]
                        )
                    )
                ]
            )

        completion = AsyncMock(return_value=chunks())
    else:
        completion = AsyncMock(return_value=response)
    monkeypatch.setattr("litellm.acompletion", completion)
    adapter = LiteLLMChatAdapter()
    request = ChatRequest(model=model, parameters={"model": model, "messages": []})
    agent = Agent.__new__(Agent)
    buffer = {}
    if stream:
        output = await adapter.open_stream(request)
        try:
            async for chunk in output:
                agent._process_tool_call_deltas(chunk.choices[0].delta.tool_calls, buffer)
        finally:
            await output.aclose()
        by_id = {call["id"]: call for call in buffer.values()}
        call = by_id["call_abc123" if google else ENCODED_ID]
        assert (
            by_id["call_second" if google else "call_second__thought__second_sig"]["function"]["name"] == "get_weather"
        )
        second = by_id["call_second" if google else "call_second__thought__second_sig"]
        assert second["provider_specific_fields"] == {"thought_signature": "explicit", "other": "keep"}
        assert call["function"]["arguments"] == '{"city":"Boston"} '
    else:
        output = await adapter.complete(request)
        call = output.model_dump()["choices"][0]["message"]["tool_calls"][0]
        assert "arguments_complete" not in call
        assert call["id"] == ("call_abc123" if google else ENCODED_ID)
    assert call.get("provider_specific_fields") == ({"thought_signature": SIGNATURE} if google else None)
    assert original.id == ENCODED_ID
    assert getattr(original, "provider_specific_fields", None) is None


def test_collector_keeps_opaque_native_ids_and_existing_explicit_signature():
    agent = Agent.__new__(Agent)
    buffer = {}
    agent._process_tool_call_deltas(
        [
            ToolCall(
                id=ENCODED_ID,
                index=0,
                function=FunctionCall(name="get_weather", arguments="{}"),
                provider_specific_fields={"thought_signature": "already-decoded", "other": "keep"},
            ),
        ],
        buffer,
    )
    (call,) = buffer.values()
    assert call["id"] == ENCODED_ID
    assert call["provider_specific_fields"] == {"thought_signature": "already-decoded", "other": "keep"}


def _history_with_signature() -> list[dict]:
    return [
        {"role": "user", "content": "check the weather"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_abc123",
                    "type": "function",
                    "function": {"name": "get_weather", "arguments": '{"city": "Boston"}'},
                    "provider_specific_fields": {"thought_signature": SIGNATURE},
                }
            ],
            "reasoning_provenance": {"model": "gemini/gemini-3.5-flash", "account": None, "tools_digest": "d"},
        },
        {"role": "tool", "tool_call_id": "call_abc123", "name": "get_weather", "content": '{"temp": 72}'},
    ]


@pytest.fixture()
def service(admitted_budget_context):
    with patch("framework.llm.providers.litellm_transport.litellm"):
        svc = LiteLLMService.__new__(LiteLLMService)
        svc.default_model = "openai/gpt-5.4"
        svc.request_timeout = 60
        svc._tenant_llm_service = None
        svc._provider_capacity = ProviderCapacity(1)
        return svc


async def _run_chat_completion(service: LiteLLMService, messages: list[dict], model: str) -> dict:
    """Drive a non-stream create_chat_completion and return acompletion kwargs."""
    fake_response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content="done",
                    tool_calls=[
                        SimpleNamespace(
                            id=ENCODED_ID,
                            type="function",
                            function=SimpleNamespace(name="get_weather", arguments="{}"),
                        )
                    ],
                )
            )
        ],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )
    with (
        patch("framework.llm.providers.litellm_transport.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
        patch("framework.billing.usage_recording.record_llm_usage_event", new=AsyncMock()),
    ):
        mock_litellm.acompletion = AsyncMock(return_value=fake_response)
        output = await service.create_chat_completion(
            messages=messages,
            tools=[
                {
                    "type": "function",
                    "function": {"name": "get_weather", "parameters": {"type": "object", "properties": {}}},
                }
            ],
            tool_choice="none",
            model=model,
            temperature=0.7,
            stream=False,
        )
        assert output.choices[0].message.tool_calls[0].id == (
            "call_abc123" if model.startswith("gemini/") else ENCODED_ID
        )
        return mock_litellm.acompletion.call_args.kwargs


class TestOutgoingRequests:
    async def test_gemini_request_keeps_thought_signature(self, service):
        kwargs = await _run_chat_completion(service, _history_with_signature(), "gemini/gemini-3.5-flash")
        sent_tool_call = kwargs["messages"][1]["tool_calls"][0]
        assert sent_tool_call["provider_specific_fields"] == {"thought_signature": SIGNATURE}
        assert sent_tool_call["id"] == "call_abc123"

    async def test_non_gemini_request_never_receives_thought_signature(self, service):
        history = _history_with_signature()
        kwargs = await _run_chat_completion(service, history, "openai/gpt-5.4")
        sent_tool_call = kwargs["messages"][1]["tool_calls"][0]
        assert "provider_specific_fields" not in sent_tool_call
        assert sent_tool_call["id"] == "call_abc123"
        # The in-memory history (shared with the rebuild cache) keeps its
        # signature — the strip copies entries instead of mutating them.
        assert history[1]["tool_calls"][0]["provider_specific_fields"] == {"thought_signature": SIGNATURE}

    @pytest.mark.parametrize("target", ["gemini/gemini-3.5-flash", "openai/gpt-5.4"])
    async def test_legacy_call_and_output_ids_follow_producer_scope(self, service, target):
        history = _history_with_signature()
        call = history[1]["tool_calls"][0]
        del call["provider_specific_fields"]
        call["id"] = history[2]["tool_call_id"] = ENCODED_ID
        dispatched = (await _run_chat_completion(service, history, target))["messages"]
        sent = dispatched[1]["tool_calls"][0]
        assert sent["id"] == dispatched[2]["tool_call_id"] == "call_abc123"
        if target.startswith("gemini/"):
            assert sent["provider_specific_fields"] == {"thought_signature": SIGNATURE}
        else:
            assert SIGNATURE not in str(dispatched)
        assert call["id"] == history[2]["tool_call_id"] == ENCODED_ID

    async def test_gemini_request_without_signatures_is_unchanged(self, service):
        history = _history_with_signature()
        del history[1]["tool_calls"][0]["provider_specific_fields"]
        kwargs = await _run_chat_completion(service, history, "gemini/gemini-3.5-flash")
        sent_tool_call = kwargs["messages"][1]["tool_calls"][0]
        assert "provider_specific_fields" not in sent_tool_call


class TestToolCallsWithoutThoughtSignatures:
    def test_strips_signature_and_drops_empty_provider_fields(self):
        original = [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "t", "arguments": "{}"},
                "provider_specific_fields": {"thought_signature": SIGNATURE},
            }
        ]
        stripped = tool_calls_without_thought_signatures(original)
        assert "provider_specific_fields" not in stripped[0]
        assert original[0]["provider_specific_fields"] == {"thought_signature": SIGNATURE}

    def test_preserves_other_provider_fields(self):
        original = [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "t", "arguments": "{}"},
                "provider_specific_fields": {"thought_signature": SIGNATURE, "other": "keep"},
            }
        ]
        stripped = tool_calls_without_thought_signatures(original)
        assert stripped[0]["provider_specific_fields"] == {"other": "keep"}

    def test_returns_same_list_when_nothing_to_strip(self):
        original = [{"id": "call_1", "type": "function", "function": {"name": "t", "arguments": "{}"}}]
        assert tool_calls_without_thought_signatures(original) is original
