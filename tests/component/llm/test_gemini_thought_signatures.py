"""Gemini thought-signature round-trip.

Google's Gemini reasoning models attach ``thoughtSignature`` tokens to
function-call parts; subsequent requests in a multi-turn function-calling
loop must return each signature with its assistant function call (gemini-3
validates them — LiteLLM substitutes a dummy "skip validator" signature when
one is missing, which keeps requests legal but discards reasoning context).

LiteLLM (1.84.0) surfaces signatures by embedding them into chat-completion
tool call ids (``call_<uuid>__thought__<base64>``) on both streamed deltas
and non-stream messages. The harness splits the signature out at capture —
the raw id would overflow the 255-char ``conversation_parts.call_id`` column
— and carries it on the tool call's
``provider_specific_fields.thought_signature``, the input field LiteLLM
reads first when folding signatures back into Gemini ``functionCall`` parts.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from framework.agents.agent import Agent
from framework.llm.litellm_service import (
    LiteLLMService,
    _fold_encoded_thought_signatures,
    _tool_calls_without_thought_signatures,
    split_gemini_thought_signature,
)

pytestmark = [
    pytest.mark.core,
    pytest.mark.unit,
]

SIGNATURE = "EsoBCkgIDhABGAIiP2J"
ENCODED_ID = f"call_abc123__thought__{SIGNATURE}"


# ---------------------------------------------------------------------------
# split_gemini_thought_signature
# ---------------------------------------------------------------------------


class TestSplitGeminiThoughtSignature:
    def test_splits_encoded_id(self):
        assert split_gemini_thought_signature(ENCODED_ID) == ("call_abc123", SIGNATURE)

    def test_plain_id_passes_through(self):
        assert split_gemini_thought_signature("call_abc123") == ("call_abc123", None)

    def test_separator_with_empty_signature_yields_none(self):
        assert split_gemini_thought_signature("call_abc123__thought__") == ("call_abc123", None)


# ---------------------------------------------------------------------------
# Stream capture: encoded delta id → clean id + provider_specific_fields
# ---------------------------------------------------------------------------


class TestStreamCapture:
    def test_encoded_delta_id_is_split_into_provider_specific_fields(self):
        agent = Agent.__new__(Agent)
        tool_calls_buffer: dict[str, dict] = {}

        agent._process_tool_call_deltas(
            [
                SimpleNamespace(
                    index=0,
                    id=ENCODED_ID,
                    function=SimpleNamespace(name="get_weather", arguments='{"city": "Boston"}'),
                )
            ],
            tool_calls_buffer,
        )

        (tool_call,) = tool_calls_buffer.values()
        assert tool_call["id"] == "call_abc123"
        assert tool_call["provider_specific_fields"] == {"thought_signature": SIGNATURE}
        assert tool_call["function"] == {"name": "get_weather", "arguments": '{"city": "Boston"}'}

    def test_parallel_calls_keep_their_own_signatures(self):
        agent = Agent.__new__(Agent)
        tool_calls_buffer: dict[str, dict] = {}

        agent._process_tool_call_deltas(
            [
                SimpleNamespace(
                    index=0,
                    id="call_a__thought__sig_a",
                    function=SimpleNamespace(name="tool_a", arguments="{}"),
                ),
                SimpleNamespace(
                    index=1,
                    id="call_b__thought__sig_b",
                    function=SimpleNamespace(name="tool_b", arguments="{}"),
                ),
            ],
            tool_calls_buffer,
        )

        by_id = {tc["id"]: tc for tc in tool_calls_buffer.values()}
        assert by_id["call_a"]["provider_specific_fields"] == {"thought_signature": "sig_a"}
        assert by_id["call_b"]["provider_specific_fields"] == {"thought_signature": "sig_b"}

    def test_plain_delta_id_carries_no_provider_specific_fields(self):
        agent = Agent.__new__(Agent)
        tool_calls_buffer: dict[str, dict] = {}

        agent._process_tool_call_deltas(
            [
                SimpleNamespace(
                    index=0,
                    id="call_plain",
                    function=SimpleNamespace(name="tool_a", arguments="{}"),
                )
            ],
            tool_calls_buffer,
        )

        (tool_call,) = tool_calls_buffer.values()
        assert tool_call["id"] == "call_plain"
        assert "provider_specific_fields" not in tool_call


# ---------------------------------------------------------------------------
# Non-stream capture: _fold_encoded_thought_signatures
# ---------------------------------------------------------------------------


class TestNonStreamFold:
    def test_moves_signature_from_id_to_provider_specific_fields(self):
        tool_call = SimpleNamespace(
            id=ENCODED_ID,
            type="function",
            function=SimpleNamespace(name="get_weather", arguments="{}"),
            provider_specific_fields=None,
        )
        result = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=[tool_call]))])

        folded = _fold_encoded_thought_signatures(result)
        folded_tool_call = folded.choices[0].message.tool_calls[0]

        assert folded is not result
        assert folded_tool_call is not tool_call
        assert folded_tool_call.id == "call_abc123"
        assert folded_tool_call.provider_specific_fields == {"thought_signature": SIGNATURE}
        assert tool_call.id == ENCODED_ID
        assert tool_call.provider_specific_fields is None

    def test_existing_provider_specific_fields_signature_wins(self):
        tool_call = SimpleNamespace(
            id=ENCODED_ID,
            provider_specific_fields={"thought_signature": "existing"},
        )
        result = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=[tool_call]))])

        folded = _fold_encoded_thought_signatures(result)
        folded_tool_call = folded.choices[0].message.tool_calls[0]

        assert folded_tool_call.id == "call_abc123"
        assert folded_tool_call.provider_specific_fields == {"thought_signature": "existing"}
        assert tool_call.id == ENCODED_ID
        assert tool_call.provider_specific_fields == {"thought_signature": "existing"}

    def test_noop_for_plain_ids_and_responses_without_tool_calls(self):
        tool_call = SimpleNamespace(id="call_plain", provider_specific_fields=None)
        result = SimpleNamespace(
            choices=[
                SimpleNamespace(message=SimpleNamespace(tool_calls=[tool_call])),
                SimpleNamespace(message=SimpleNamespace(tool_calls=None)),
                SimpleNamespace(message=None),
            ]
        )

        folded = _fold_encoded_thought_signatures(result)

        assert folded is result
        assert tool_call.id == "call_plain"
        assert tool_call.provider_specific_fields is None

    def test_copies_litellm_models_and_preserves_serialized_provider_fields(self):
        from litellm.types.utils import ChatCompletionMessageToolCall, Choices, Message, ModelResponse

        tool_call = ChatCompletionMessageToolCall(
            id=ENCODED_ID,
            type="function",
            function={"name": "get_weather", "arguments": "{}"},
        )
        result = ModelResponse(choices=[Choices(message=Message(content="", tool_calls=[tool_call]))])

        folded = _fold_encoded_thought_signatures(result)
        folded_tool_call = folded.choices[0].message.tool_calls[0]

        assert folded is not result
        assert folded.choices[0] is not result.choices[0]
        assert folded.choices[0].message is not result.choices[0].message
        assert folded_tool_call is not tool_call
        assert folded_tool_call.id == "call_abc123"
        assert folded_tool_call.provider_specific_fields == {"thought_signature": SIGNATURE}
        assert folded.model_dump()["choices"][0]["message"]["tool_calls"][0]["provider_specific_fields"] == {
            "thought_signature": SIGNATURE
        }
        assert result.choices[0].message.tool_calls[0].id == ENCODED_ID
        assert "provider_specific_fields" not in result.model_dump()["choices"][0]["message"]["tool_calls"][0]


# ---------------------------------------------------------------------------
# Outgoing requests: Gemini replays the field, everyone else never sees it
# ---------------------------------------------------------------------------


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
def service():
    with patch("framework.llm.litellm_service.litellm"):
        svc = LiteLLMService.__new__(LiteLLMService)
        svc.default_model = "openai/gpt-5.4"
        svc.request_timeout = 60
        svc.enable_token_counting = True
        svc.enable_cost_tracking = True
        svc._tenant_llm_service = None
        svc._llm_semaphore = asyncio.BoundedSemaphore(1)
        return svc


async def _run_chat_completion(service: LiteLLMService, messages: list[dict], model: str) -> dict:
    """Drive a non-stream create_chat_completion and return acompletion kwargs."""
    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="done", tool_calls=None))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )
    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.acompletion = AsyncMock(return_value=fake_response)
        await service.create_chat_completion(
            messages=messages,
            model=model,
            temperature=0.7,
            stream=False,
        )
        return mock_litellm.acompletion.call_args.kwargs


class TestOutgoingRequests:
    @pytest.mark.asyncio
    async def test_gemini_request_keeps_thought_signature(self, service):
        kwargs = await _run_chat_completion(service, _history_with_signature(), "gemini/gemini-3.5-flash")
        sent_tool_call = kwargs["messages"][1]["tool_calls"][0]
        assert sent_tool_call["provider_specific_fields"] == {"thought_signature": SIGNATURE}
        assert sent_tool_call["id"] == "call_abc123"

    @pytest.mark.asyncio
    async def test_non_gemini_request_never_receives_thought_signature(self, service):
        history = _history_with_signature()
        kwargs = await _run_chat_completion(service, history, "anthropic/claude-sonnet-4-6")
        sent_tool_call = kwargs["messages"][1]["tool_calls"][0]
        assert "provider_specific_fields" not in sent_tool_call
        assert sent_tool_call["id"] == "call_abc123"
        # The in-memory history (shared with the rebuild cache) keeps its
        # signature — the strip copies entries instead of mutating them.
        assert history[1]["tool_calls"][0]["provider_specific_fields"] == {"thought_signature": SIGNATURE}

    @pytest.mark.asyncio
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
        stripped = _tool_calls_without_thought_signatures(original)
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
        stripped = _tool_calls_without_thought_signatures(original)
        assert stripped[0]["provider_specific_fields"] == {"other": "keep"}

    def test_returns_same_list_when_nothing_to_strip(self):
        original = [{"id": "call_1", "type": "function", "function": {"name": "t", "arguments": "{}"}}]
        assert _tool_calls_without_thought_signatures(original) is original
