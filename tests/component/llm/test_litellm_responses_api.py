"""
Tests for LiteLLMService.create_response() -- aresponses() for native chaining providers,
chat-completions fallback providers, stream adapters, and reasoning capture.
"""

from contextlib import contextmanager
from decimal import Decimal
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from litellm.exceptions import BadRequestError, ContextWindowExceededError, RateLimitError
import pytest

from framework.llm.litellm_service import (
    InvalidPreviousResponseIdError,
    LiteLLMService,
    LLMProtocolError,
    ProviderCostReceiptMissingError,
    RedactedProviderDiagnosticError,
)
from framework.llm.reasoning import ReasoningConfig
from framework.models.enums import CACHED_TOOL_RESULT_KEY, MessageRole


def previous_response_not_found_error(message: str, *, body: dict | None = None) -> BadRequestError:
    return BadRequestError(
        message=message,
        model="grok-4-1-fast-non-reasoning",
        llm_provider="xai",
        body=body,
    )


SLACK_GET_MESSAGE_TOOL = {
    "type": "function",
    "function": {
        "name": "slack_get_message",
        "description": "Fetch a Slack message.",
        "parameters": {"type": "object", "properties": {}},
    },
}


def _resolved_credentials(params: dict | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        params=params or {},
        billing_scope_id="billing-scope-test",
        credential_version_id="credential-version-test",
        billing_scope_kind="platform",
        pricing_authorization="standard_list",
    )


def _attach_required_provider_receipt(result, *, model: str) -> None:
    """Keep general response-path fixtures valid under exact-receipt accounting."""
    if not model.startswith("xai/"):
        return
    usage = getattr(result, "usage", None)
    if usage is not None and not hasattr(usage, "cost_in_usd_ticks"):
        usage.cost_in_usd_ticks = 0


@contextmanager
def mocked_non_stream_responses(
    fake_result,
    *,
    model: str = "xai/grok-4",
    attach_receipt: bool = True,
):
    if attach_receipt:
        _attach_required_provider_receipt(fake_result, model=model)
    with (
        patch("framework.llm.litellm_service._litellm_any") as mock_litellm,
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model=model)),
        ),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    params={},
                    billing_scope_id="billing-scope-test",
                    credential_version_id="credential-version-test",
                    billing_scope_kind="platform",
                    pricing_authorization="standard_list",
                )
            ),
        ),
        patch(
            "framework.llm.litellm_service.admit_llm_request",
            new=AsyncMock(return_value=None),
        ),
        patch("framework.llm.litellm_service.record_llm_usage_event", new_callable=AsyncMock),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.llm.litellm_service.start_span"),
        patch("framework.llm.litellm_service._emit_llm_histograms_async"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.aresponses = AsyncMock(return_value=fake_result)
        mock_litellm.num_retries = 3
        mock_litellm.request_timeout = 60
        mock_litellm.max_budget = 100
        mock_litellm.budget_duration = "30d"
        yield mock_litellm


# ---------------------------------------------------------------------------
# previous_response_id support detection
# ---------------------------------------------------------------------------


class TestCatalogTransport:
    @pytest.mark.parametrize(
        ("model", "uses_responses"),
        [
            ("openai/gpt-5.4", True),
            ("xai/grok-4", True),
            ("anthropic/claude-sonnet-4-6", False),
            ("gemini/gemini-3.5-flash-lite", False),
            ("bedrock/anthropic.claude-sonnet-5-5", False),
            ("openrouter/openai/gpt-5.4", False),
        ],
    )
    def test_transport_comes_from_the_catalog(self, model, uses_responses):
        assert LiteLLMService._uses_responses_transport(model) is uses_responses

    def test_model_without_catalog_spec_uses_chat_completions(self):
        assert LiteLLMService._uses_responses_transport("custom/byo-model") is False


# ---------------------------------------------------------------------------
# Message conversion (chat-completions -> Responses API input)
# ---------------------------------------------------------------------------


class TestMessagesToResponsesInput:
    def test_system_becomes_developer(self):
        result = LiteLLMService._messages_to_responses_input([{"role": "system", "content": "You are helpful."}])
        assert result == [{"role": "developer", "content": "You are helpful."}]

    def test_user_and_assistant_passthrough(self):
        result = LiteLLMService._messages_to_responses_input(
            [
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "hello"},
            ]
        )
        assert result == [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
        ]

    def test_openai_gpt5_normalizes_chat_text_parts(self):
        result = LiteLLMService._messages_to_responses_input(
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "please inspect attachment"},
                    ],
                }
            ],
            model="openai/gpt-5.4",
        )
        assert result == [{"role": "user", "content": [{"type": "input_text", "text": "please inspect attachment"}]}]

    def test_non_openai_models_normalize_chat_text_parts_for_responses(self):
        result = LiteLLMService._messages_to_responses_input(
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "please inspect attachment"},
                    ],
                }
            ],
            model="anthropic/claude-sonnet-4-6",
        )
        assert result == [{"role": "user", "content": [{"type": "input_text", "text": "please inspect attachment"}]}]

    def test_assistant_tool_calls_become_function_call_items(self):
        result = LiteLLMService._messages_to_responses_input(
            [
                {"role": "assistant", "content": "Checking weather..."},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_weather_1",
                            "type": "function",
                            "function": {
                                "name": "get_weather",
                                "arguments": '{"city":"Paris"}',
                            },
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "call_weather_1", "content": '{"temp": 72}'},
            ]
        )
        assert result == [
            {"role": "assistant", "content": "Checking weather..."},
            {
                "type": "function_call",
                "call_id": "call_weather_1",
                "name": "get_weather",
                "arguments": '{"city":"Paris"}',
            },
            {"type": "function_call_output", "call_id": "call_weather_1", "output": '{"temp": 72}'},
        ]

    def test_tool_message_to_function_call_output(self):
        result = LiteLLMService._messages_to_responses_input(
            [
                {"role": "tool", "content": '{"temp": 72}', "tool_call_id": "call_abc"},
            ]
        )
        assert result == [
            {"type": "function_call_output", "call_id": "call_abc", "output": '{"temp": 72}'},
        ]

    def test_rejects_arbitrary_value_object_as_role(self):
        class FakeRole:
            value = "user"

        with pytest.raises(ValueError, match="Unsupported message role for Responses API"):
            LiteLLMService._messages_to_responses_input([{"role": FakeRole(), "content": "test"}])

    def test_assistant_reasoning_content_not_round_tripped_on_responses_path(self):
        # Only OpenAI/xAI reach _messages_to_responses_input (see the
        # catalog transport dispatch in create_response).
        # Those providers manage reasoning state server-side via
        # ``previous_response_id``; passing reasoning back here would
        # double-count tokens and invalidate the Responses cache.
        # Providers that need explicit history (Anthropic, Gemini, ...)
        # bypass this function entirely and use chat completions, where
        # LiteLLM's native adapter preserves provider-specific reasoning
        # payloads (e.g. Anthropic ``thinking_blocks`` with signatures).
        result = LiteLLMService._messages_to_responses_input(
            [
                {
                    "role": "assistant",
                    "content": "",
                    "reasoning_content": "Need to inspect Salesforce before querying.",
                    "tool_calls": [
                        {
                            "id": "call_salesforce_1",
                            "type": "function",
                            "function": {
                                "name": "query_salesforce",
                                "arguments": '{"soql":"SELECT Id FROM Account LIMIT 1"}',
                            },
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "call_salesforce_1", "content": '{"records": []}'},
            ],
            model="openai/gpt-5.4",
        )
        # Empty content → only the function_call item is emitted; plain-text
        # reasoning is dropped (no <thinking> wrap, no text round-trip).
        # Encrypted reasoning replay uses the structured ``reasoning_items``
        # payload instead — see TestEncryptedReasoningReplay.
        assert result == [
            {
                "type": "function_call",
                "call_id": "call_salesforce_1",
                "name": "query_salesforce",
                "arguments": '{"soql":"SELECT Id FROM Account LIMIT 1"}',
            },
            {"type": "function_call_output", "call_id": "call_salesforce_1", "output": '{"records": []}'},
        ]


# ---------------------------------------------------------------------------
# Tool format conversion (chat-completions -> Responses API)
# ---------------------------------------------------------------------------


class TestToolsToResponsesFormat:
    @pytest.mark.parametrize("strict", [None, False, True])
    def test_converts_chat_completions_format(self, strict):
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "Get weather",
                    "parameters": {
                        "type": "object",
                        "properties": {"city": {"type": "string"}, "units": {"type": "string"}},
                        "required": ["city"],
                    },
                },
            },
        ]
        if strict is not None:
            tools[0]["function"]["strict"] = strict
        result = LiteLLMService._tools_to_responses_format(tools)
        assert result == [
            {
                "type": "function",
                "name": "get_weather",
                "description": "Get weather",
                "parameters": {
                    "type": "object",
                    "properties": {"city": {"type": "string"}, "units": {"type": "string"}},
                    "required": ["city"],
                },
                "strict": strict if strict is not None else False,
            },
        ]

    def test_passes_through_already_flat_format(self):
        tools = [
            {"type": "function", "name": "get_weather", "description": "Get weather", "parameters": {}},
        ]
        result = LiteLLMService._tools_to_responses_format(tools)
        assert result == tools

    def test_empty_list(self):
        assert LiteLLMService._tools_to_responses_format([]) == []


# ---------------------------------------------------------------------------
# Stream adapter (Responses API events -> chat-completion chunks)
# ---------------------------------------------------------------------------


class TestStreamAdapter:
    @pytest.mark.asyncio
    async def test_text_deltas_normalized(self):
        """Text deltas appear as chunk.choices[0].delta.content."""

        async def fake_stream():
            yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta="Hello ")
            yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta="world")
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(
                    id="resp_123",
                    output=[],
                    usage=SimpleNamespace(input_tokens=5, output_tokens=2, total_tokens=7),
                ),
            )

        service = LiteLLMService(enable_cost_tracking=False)
        meta: dict = {}
        chunks = []
        async for chunk in service._adapt_responses_stream(fake_stream(), meta):
            chunks.append(chunk)

        assert len(chunks) == 2
        assert chunks[0].choices[0].delta.content == "Hello "
        assert chunks[1].choices[0].delta.content == "world"
        assert meta["response_id"] == "resp_123"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("shape", ["empty", "opening_metadata", "partial_text"])
    async def test_stream_without_terminal_event_is_protocol_error(self, shape, monkeypatch):
        """EOF preserves protocol failure and distinguishes raw metadata from output."""
        clock = [100.0]
        monkeypatch.setattr("framework.llm.litellm_service.time.perf_counter", lambda: clock[0])

        async def fake_stream():
            if shape == "opening_metadata":
                response = SimpleNamespace(id="resp_unfinished", status="in_progress", instructions="private prompt")
                yield SimpleNamespace(type="response.created", response=response)
                yield SimpleNamespace(type="response.in_progress", response=response)
            elif shape == "partial_text":
                yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta="partial")
            clock[0] = 100.25

        service = LiteLLMService(enable_cost_tracking=False)
        meta: dict = {}
        chunks = []
        with pytest.raises(LLMProtocolError, match="without a terminal event"):
            async for chunk in service._adapt_responses_stream(fake_stream(), meta, model="openai/gpt-5.4"):
                chunks.append(chunk)
        fields = meta["_trace_diagnostics"]["stream_model_response"]["fields"]
        assert "responses_terminal_event" not in fields
        assert fields["responses_event_count"] == {"empty": 0, "opening_metadata": 2, "partial_text": 1}[shape]
        if shape == "empty":
            assert "responses_last_event_type" not in fields
        else:
            assert fields["responses_last_event_type"] == (
                "response.in_progress" if shape == "opening_metadata" else "response.output_text.delta"
            )
        assert fields["responses_adapter_elapsed_ms"] == 250.0
        if shape == "opening_metadata":
            assert fields["responses_observed_response_id"] == "resp_unfinished"
            assert fields["responses_observed_status"] == "in_progress"
        else:
            assert "responses_observed_response_id" not in fields
            assert "responses_observed_status" not in fields
        assert fields["responses_public_text_chunk_count"] == (1 if shape == "partial_text" else 0)
        assert len(chunks) == (1 if shape == "partial_text" else 0)
        assert "private prompt" not in str(meta)

    @pytest.mark.asyncio
    async def test_multi_part_text_concatenated_verbatim(self):
        """Distinct content parts concatenate verbatim with no fabricated separator.

        Injecting ``\\n\\n`` between parts corrupts the persisted content buffer
        and artifact/JSON parsing in Agent.chat() — the separator is read as
        literal model output, not a structural boundary.
        """

        async def fake_stream():
            yield SimpleNamespace(
                type="response.output_text.delta",
                output_index=0,
                content_index=0,
                delta="One shot.",
            )
            yield SimpleNamespace(
                type="response.output_text.delta",
                output_index=0,
                content_index=1,
                delta="I’m checking the remaining two runs now.",
            )
            yield SimpleNamespace(
                type="response.output_text.delta",
                output_index=0,
                content_index=2,
                delta="Quick update: Nvidia is done.",
            )
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_parts", output=[]),
            )

        service = LiteLLMService(enable_cost_tracking=False)
        meta: dict = {}
        chunks = []
        async for chunk in service._adapt_responses_stream(fake_stream(), meta):
            chunks.append(chunk)

        assembled = "".join(c.choices[0].delta.content for c in chunks)
        assert assembled == "One shot.I’m checking the remaining two runs now.Quick update: Nvidia is done."
        assert "\n\n" not in assembled

    @pytest.mark.asyncio
    async def test_response_incomplete_preserves_partial_text_and_finishes_length(self):
        """Responses truncation is a terminal status, not provider protocol drift."""

        async def fake_stream():
            yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta="Partial answer")
            yield SimpleNamespace(
                type="response.incomplete",
                response=SimpleNamespace(
                    id="resp_incomplete",
                    output=[],
                    usage=SimpleNamespace(input_tokens=9, output_tokens=4, total_tokens=13),
                ),
            )

        service = LiteLLMService(enable_cost_tracking=False)
        meta: dict = {}
        chunks = []
        async for chunk in service._adapt_responses_stream(fake_stream(), meta):
            chunks.append(chunk)

        assert [(chunk.choices[0].delta.content, chunk.choices[0].finish_reason) for chunk in chunks] == [
            ("Partial answer", None),
            (None, "length"),
        ]
        assert meta["response_id"] == "resp_incomplete"
        assert meta["_usage"]["input_tokens"] == 9
        assert meta["_usage"]["output_tokens"] == 4

    @pytest.mark.asyncio
    async def test_reasoning_only_completed_response_records_empty_visible_output_diagnostics(self):
        """A provider can complete with reasoning but no public text/tool call; trace it explicitly."""

        async def fake_stream():
            yield SimpleNamespace(
                type="response.reasoning_summary_text.delta",
                delta="The task requires a lookup.",
                summary_index=0,
                item_id="reasoning_1",
            )
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(
                    id="resp_reasoning_only",
                    output=[
                        SimpleNamespace(
                            type="reasoning",
                            summary=[SimpleNamespace(text="The task requires a lookup.")],
                            content=[],
                        ),
                    ],
                    usage=SimpleNamespace(
                        input_tokens=25,
                        output_tokens=96,
                        output_tokens_details=SimpleNamespace(reasoning_tokens=96),
                    ),
                ),
            )

        service = LiteLLMService(enable_cost_tracking=False)
        meta: dict = {}
        chunks = []
        async for chunk in service._adapt_responses_stream(fake_stream(), meta):
            chunks.append(chunk)

        assert [chunk.choices[0].delta.reasoning_content for chunk in chunks] == ["The task requires a lookup."]
        fields = meta["_trace_diagnostics"]["stream_model_response"]["fields"]
        assert fields["responses_terminal_event"] == "response.completed"
        assert fields["responses_visible_output_empty"] is True
        assert fields["responses_reasoning_only_output"] is True
        assert fields["responses_public_text_chunk_count"] == 0
        assert fields["responses_reasoning_chunk_count"] == 1
        assert fields["responses_terminal_reasoning_item_count"] == 1
        assert meta["_usage"]["reasoning_tokens"] == 96

    @pytest.mark.parametrize("event_type", ["response.failed", "error"])
    @pytest.mark.asyncio
    async def test_response_failure_events_remain_protocol_errors(self, event_type):
        """Provider failure events are still adapter failures; only incomplete is terminal."""

        async def fake_stream():
            yield SimpleNamespace(type=event_type, error=SimpleNamespace(message="provider failed"))

        service = LiteLLMService(enable_cost_tracking=False)
        with pytest.raises(LLMProtocolError, match="provider failure event"):
            async for _ in service._adapt_responses_stream(fake_stream(), {}, model="openai/gpt-5.4"):
                pass

    @pytest.mark.parametrize(
        "failure_event",
        [
            SimpleNamespace(
                type="error",
                error=SimpleNamespace(
                    type="insufficient_quota",
                    code="credit_balance_exhausted",
                    message="You have no credits remaining.",
                ),
            ),
            SimpleNamespace(
                type="response.failed",
                response=SimpleNamespace(
                    error=SimpleNamespace(
                        type="insufficient_quota",
                        code="credit_balance_exhausted",
                        message="You have no credits remaining.",
                    ),
                ),
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_response_credit_failure_preserves_provider_classification_metadata(self, failure_event):
        async def fake_stream():
            yield failure_event

        service = LiteLLMService(enable_cost_tracking=False)
        with pytest.raises(LLMProtocolError) as exc_info:
            async for _ in service._adapt_responses_stream(fake_stream(), {}, model="openai/gpt-5.4"):
                pass

        assert exc_info.value.provider_error_type == "insufficient_quota"
        assert exc_info.value.provider_error_code == "credit_balance_exhausted"
        assert exc_info.value.model == "openai/gpt-5.4"

    @pytest.mark.asyncio
    async def test_single_content_part_has_no_extra_separator(self):
        """A single content part (the common case) produces no separator."""

        async def fake_stream():
            yield SimpleNamespace(
                type="response.output_text.delta",
                output_index=0,
                content_index=0,
                delta="Hello ",
            )
            yield SimpleNamespace(
                type="response.output_text.delta",
                output_index=0,
                content_index=0,
                delta="world.",
            )
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_single", output=[]),
            )

        service = LiteLLMService(enable_cost_tracking=False)
        meta: dict = {}
        chunks = []
        async for chunk in service._adapt_responses_stream(fake_stream(), meta):
            chunks.append(chunk)

        assembled = "".join(c.choices[0].delta.content for c in chunks)
        assert assembled == "Hello world."

    @pytest.mark.asyncio
    async def test_multi_part_text_preserves_markdown_and_cjk_verbatim(self):
        """Verbatim concatenation does not mangle markdown formatting or CJK text."""

        async def fake_stream():
            yield SimpleNamespace(
                type="response.output_text.delta",
                output_index=0,
                content_index=0,
                delta="**Bold text.**",
            )
            yield SimpleNamespace(
                type="response.output_text.delta",
                output_index=0,
                content_index=1,
                delta="日本語のテスト",
            )
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_safe", output=[]),
            )

        service = LiteLLMService(enable_cost_tracking=False)
        meta: dict = {}
        chunks = []
        async for chunk in service._adapt_responses_stream(fake_stream(), meta):
            chunks.append(chunk)

        assembled = "".join(c.choices[0].delta.content for c in chunks)
        assert assembled == "**Bold text.**日本語のテスト"
        assert "\n\n" not in assembled

    @pytest.mark.asyncio
    async def test_tool_calls_emitted_as_final_chunk(self):
        """Tool calls are accumulated and emitted as one chunk after stream ends."""

        async def fake_stream():
            yield SimpleNamespace(
                type="response.output_item.added",
                output_index=0,
                item=SimpleNamespace(
                    type="function_call",
                    call_id="call_abc",
                    id="fc_123",
                    name="get_weather",
                    arguments="",
                    model_dump=lambda: {
                        "type": "function_call",
                        "call_id": "call_abc",
                        "id": "fc_123",
                        "name": "get_weather",
                        "arguments": "",
                    },
                ),
            )
            yield SimpleNamespace(
                type="response.function_call_arguments.delta",
                output_index=0,
                item_id="fc_123",
                delta='{"city":',
            )
            yield SimpleNamespace(
                type="response.function_call_arguments.delta",
                output_index=0,
                item_id="fc_123",
                delta='"Paris"}',
            )
            yield SimpleNamespace(
                type="response.function_call_arguments.done",
                output_index=0,
                item_id="fc_123",
                arguments='{"city":"Paris"}',
            )
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(
                    id="resp_456",
                    output=[],
                    usage=SimpleNamespace(input_tokens=10, output_tokens=5, total_tokens=15),
                ),
            )

        service = LiteLLMService(enable_cost_tracking=False)
        meta: dict = {}
        chunks = []
        async for chunk in service._adapt_responses_stream(fake_stream(), meta):
            chunks.append(chunk)

        assert len(chunks) == 1
        tc_chunk = chunks[0]
        assert tc_chunk.choices[0].finish_reason == "tool_calls"
        tc = tc_chunk.choices[0].delta.tool_calls[0]
        assert tc.id == "call_abc"
        assert tc.function.name == "get_weather"
        assert tc.function.arguments == '{"city":"Paris"}'

    @pytest.mark.asyncio
    async def test_function_arguments_with_unicode_never_become_content(self):
        """Non-ASCII tool arguments stay on the function-call channel."""

        async def fake_stream():
            yield SimpleNamespace(
                type="response.output_item.added",
                output_index=0,
                item={
                    "type": "function_call",
                    "call_id": "call_slack_1",
                    "id": "fc_slack_1",
                    "name": "slack_get_message",
                    "arguments": "",
                },
            )
            yield SimpleNamespace(
                type="response.function_call_arguments.delta",
                output_index=0,
                item_id="fc_slack_1",
                delta='{"text":"✅ Привет 中文","emoji":"white_check_mark"}',
            )
            yield SimpleNamespace(
                type="response.function_call_arguments.done",
                output_index=0,
                item_id="fc_slack_1",
                arguments='{"text":"✅ Привет 中文","emoji":"white_check_mark"}',
            )
            yield SimpleNamespace(type="response.completed", response=SimpleNamespace(id="resp_unicode", output=[]))

        service = LiteLLMService(enable_cost_tracking=False)
        chunks = []
        async for chunk in service._adapt_responses_stream(
            fake_stream(),
            {},
            expected_tool_names={"slack_get_message"},
            model="openai/gpt-5.4",
        ):
            chunks.append(chunk)

        assert len(chunks) == 1
        delta = chunks[0].choices[0].delta
        assert delta.content is None
        assert delta.tool_calls[0].function.arguments == '{"text":"✅ Привет 中文","emoji":"white_check_mark"}'

    @pytest.mark.asyncio
    async def test_public_text_tool_protocol_leak_fails_at_responses_boundary(self):
        """Screenshot-like tool protocol text in output_text is a provider channel violation."""

        async def fake_stream():
            yield SimpleNamespace(
                type="response.output_text.delta",
                output_index=0,
                delta='I am checking the Slack message.to=slack_get_message 尚度json{"channel":"C1"}',
            )

        service = LiteLLMService(enable_cost_tracking=False)
        with pytest.raises(LLMProtocolError, match="public assistant text"):
            async for _ in service._adapt_responses_stream(
                fake_stream(),
                {},
                expected_tool_names={"slack_get_message"},
                model="openai/gpt-5.4",
            ):
                pass

    @pytest.mark.asyncio
    async def test_public_text_tool_protocol_leak_detection_is_case_insensitive(self):
        """The detector must match protocol casing drift instead of matching only lowercase."""

        async def fake_stream():
            yield SimpleNamespace(
                type="response.output_text.delta",
                output_index=0,
                delta='assistant To=slack_get_message {"channel":"C1"}',
            )

        service = LiteLLMService(enable_cost_tracking=False)
        with pytest.raises(LLMProtocolError, match="public assistant text"):
            async for _ in service._adapt_responses_stream(
                fake_stream(),
                {},
                expected_tool_names={"slack_get_message"},
                model="openai/gpt-5.4",
            ):
                pass

    @pytest.mark.asyncio
    async def test_public_text_tool_protocol_split_across_deltas_fails_before_visible_content(self):
        """Protocol leakage can be split across provider chunks and must still fail before release."""

        async def fake_stream():
            yield SimpleNamespace(
                type="response.output_text.delta",
                output_index=0,
                delta="analysis to=",
            )
            yield SimpleNamespace(
                type="response.output_text.delta",
                output_index=0,
                delta='slack_get_message {"channel":"C1"}',
            )

        service = LiteLLMService(enable_cost_tracking=False)
        visible_content = []
        with pytest.raises(LLMProtocolError, match="public assistant text"):
            async for chunk in service._adapt_responses_stream(
                fake_stream(),
                {},
                expected_tool_names={"slack_get_message"},
                model="openai/gpt-5.4",
            ):
                visible_content.append(chunk.choices[0].delta.content or "")

        assert visible_content == []

    @pytest.mark.asyncio
    async def test_public_text_harmless_to_marker_streams_without_buffering_until_end(self):
        """Text that resembles the marker but cannot name an enabled tool should stream normally."""

        async def fake_stream():
            yield SimpleNamespace(
                type="response.output_text.delta",
                output_index=0,
                delta="I am going to=plain_value ",
            )
            yield SimpleNamespace(
                type="response.output_text.delta",
                output_index=0,
                delta="without tool protocol.",
            )
            yield SimpleNamespace(type="response.completed", response=SimpleNamespace(id="resp_harmless", output=[]))

        service = LiteLLMService(enable_cost_tracking=False)
        visible_content = []
        async for chunk in service._adapt_responses_stream(
            fake_stream(),
            {},
            expected_tool_names={"slack_get_message"},
            model="openai/gpt-5.4",
        ):
            visible_content.append(chunk.choices[0].delta.content or "")

        assert visible_content == [
            "I am going to=plain_value ",
            "without tool protocol.",
        ]

    @pytest.mark.asyncio
    async def test_public_text_protocol_lookbehind_requires_marker_boundary(self):
        """The streaming lookbehind should not buffer ordinary words or embedded marker text."""

        async def fake_stream():
            yield SimpleNamespace(
                type="response.output_text.delta",
                output_index=0,
                delta="what",
            )
            yield SimpleNamespace(
                type="response.output_text.delta",
                output_index=0,
                delta=" goto=slack_get_message",
            )
            yield SimpleNamespace(type="response.completed", response=SimpleNamespace(id="resp_lookbehind", output=[]))

        service = LiteLLMService(enable_cost_tracking=False)
        visible_content = []
        async for chunk in service._adapt_responses_stream(
            fake_stream(),
            {},
            expected_tool_names={"slack_get_message"},
            model="openai/gpt-5.4",
        ):
            visible_content.append(chunk.choices[0].delta.content or "")

        assert visible_content == [
            "what",
            " goto=slack_get_message",
        ]

    @pytest.mark.asyncio
    async def test_public_text_completed_non_tool_prefix_streams_without_buffering_until_end(self):
        """A completed token that merely prefixes an enabled tool name is not pending protocol."""

        async def fake_stream():
            yield SimpleNamespace(
                type="response.output_text.delta",
                output_index=0,
                delta="I am going to=slack ",
            )
            yield SimpleNamespace(
                type="response.output_text.delta",
                output_index=0,
                delta="without naming a tool.",
            )
            yield SimpleNamespace(type="response.completed", response=SimpleNamespace(id="resp_prefix", output=[]))

        service = LiteLLMService(enable_cost_tracking=False)
        visible_content = []
        async for chunk in service._adapt_responses_stream(
            fake_stream(),
            {},
            expected_tool_names={"slack_get_message"},
            model="openai/gpt-5.4",
        ):
            visible_content.append(chunk.choices[0].delta.content or "")

        assert visible_content == [
            "I am going to=slack ",
            "without naming a tool.",
        ]

    @pytest.mark.parametrize(
        ("text", "tool_name"),
        [
            ('I am pulling context.to=slack_history 天天中彩在线大奖?{"channel":"C1"}', "slack_history"),
            ('analysis to=slack_get_message 尚度 0 code: {"channel":"C1"}', "slack_get_message"),
            ('to=get_channel_history 大发快3分分彩json{"channel_id":"C1"}', "get_channel_history"),
            ('中文to=get_channel_history json{"channel_id":"C1"}', "get_channel_history"),
            ('швкççc_assistant to=get_channel_history code 时时彩 0json{"channel_id":"C1"}', "get_channel_history"),
            ('assistant to=post_message 天天彩在线与你同行json{"channel_id":"C1"}', "post_message"),
        ],
    )
    @pytest.mark.asyncio
    async def test_public_text_tool_protocol_leaks_with_cjk_and_cyrillic_fail(self, text, tool_name):
        """Screenshot-shaped non-English fragments fail because protocol leaked."""

        async def fake_stream():
            yield SimpleNamespace(
                type="response.output_text.delta",
                output_index=0,
                delta=text,
            )

        service = LiteLLMService(enable_cost_tracking=False)
        with pytest.raises(LLMProtocolError, match="public assistant text"):
            async for _ in service._adapt_responses_stream(
                fake_stream(),
                {},
                expected_tool_names={tool_name},
                model="openai/gpt-5.4",
            ):
                pass

    @pytest.mark.asyncio
    async def test_public_unicode_without_tool_protocol_remains_content(self):
        """Public Unicode is allowed; only hidden tool protocol on the public channel fails."""

        async def fake_stream():
            yield SimpleNamespace(
                type="response.output_text.delta",
                output_index=0,
                delta="Here is the Slack message text: ✅ Привет 中文",
            )
            yield SimpleNamespace(type="response.completed", response=SimpleNamespace(id="resp_unicode", output=[]))

        service = LiteLLMService(enable_cost_tracking=False)
        chunks = []
        async for chunk in service._adapt_responses_stream(
            fake_stream(),
            {},
            expected_tool_names={"slack_get_message"},
            model="openai/gpt-5.4",
        ):
            chunks.append(chunk)

        assert (
            "".join(chunk.choices[0].delta.content or "" for chunk in chunks)
            == "Here is the Slack message text: ✅ Привет 中文"
        )

    @pytest.mark.asyncio
    async def test_refusal_deltas_stream_as_assistant_content(self):
        """Refusal text is public assistant content, not an unsupported event."""

        async def fake_stream():
            yield SimpleNamespace(type="response.refusal.delta", output_index=0, delta="I can't help with that.")
            yield SimpleNamespace(type="response.refusal.done")
            yield SimpleNamespace(type="response.completed", response=SimpleNamespace(id="resp_refusal", output=[]))

        service = LiteLLMService(enable_cost_tracking=False)
        chunks = []
        async for chunk in service._adapt_responses_stream(fake_stream(), {}, model="openai/gpt-5.4"):
            chunks.append(chunk)

        assert [chunk.choices[0].delta.content for chunk in chunks] == ["I can't help with that."]

    @pytest.mark.asyncio
    async def test_text_delta_without_output_index_is_protocol_error(self):
        """Responses output events must carry provider output_index instead of defaulting to zero."""

        async def fake_stream():
            yield SimpleNamespace(
                type="response.output_text.delta",
                delta="Hello",
            )

        service = LiteLLMService(enable_cost_tracking=False)
        with pytest.raises(LLMProtocolError, match="missing required output_index"):
            async for _ in service._adapt_responses_stream(fake_stream(), {}, model="openai/gpt-5.4"):
                pass

    @pytest.mark.parametrize("output_index", ["0", 0.0, True])
    @pytest.mark.asyncio
    async def test_text_delta_with_non_integer_output_index_is_protocol_error(self, output_index):
        """Responses output_index is an integer contract, not a value to coerce."""

        async def fake_stream():
            yield SimpleNamespace(
                type="response.output_text.delta",
                output_index=output_index,
                delta="Hello",
            )

        service = LiteLLMService(enable_cost_tracking=False)
        with pytest.raises(LLMProtocolError, match="invalid output_index"):
            async for _ in service._adapt_responses_stream(fake_stream(), {}, model="openai/gpt-5.4"):
                pass

    @pytest.mark.parametrize(
        ("events", "error_match"),
        [
            (
                [SimpleNamespace(type="response.output_text.delta", output_index=0, delta={"text": "Hello"})],
                "text delta must be a string",
            ),
            (
                [SimpleNamespace(type="response.reasoning.delta", delta={"text": "thinking"})],
                "reasoning delta must be a string",
            ),
            (
                [
                    SimpleNamespace(
                        type="response.function_call_arguments.delta",
                        output_index=0,
                        item_id="fc_1",
                        delta={"channel": "C1"},
                    )
                ],
                "function-call argument delta must be a string",
            ),
            (
                [
                    SimpleNamespace(
                        type="response.output_item.added",
                        output_index=0,
                        item={
                            "type": "function_call",
                            "call_id": "call_slack_1",
                            "id": "fc_slack_1",
                            "name": "slack_get_message",
                            "arguments": "",
                        },
                    ),
                    SimpleNamespace(
                        type="response.function_call_arguments.done",
                        output_index=0,
                        arguments={"channel": "C1"},
                    ),
                ],
                "function-call arguments.done must be a string",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_response_stream_delta_payloads_must_be_strings(self, events, error_match):
        """String-bearing Responses deltas must stay exact instead of accepting arbitrary payloads."""

        async def fake_stream():
            for event in events:
                yield event

        service = LiteLLMService(enable_cost_tracking=False)
        with pytest.raises(LLMProtocolError, match=error_match):
            async for _ in service._adapt_responses_stream(fake_stream(), {}, model="openai/gpt-5.4"):
                pass

    @pytest.mark.parametrize(
        ("item", "error_match"),
        [
            (None, "must carry an object item"),
            ({}, "must carry an object item"),
            ({"id": "msg_1"}, "string item.type"),
            ({"type": None}, "string item.type"),
        ],
    )
    @pytest.mark.asyncio
    async def test_output_item_added_with_invalid_item_shape_is_protocol_error(self, item, error_match):
        """Responses output_item.added must carry typed item metadata."""

        async def fake_stream():
            event = SimpleNamespace(type="response.output_item.added", output_index=0)
            if item is not None:
                event.item = item
            yield event

        service = LiteLLMService(enable_cost_tracking=False)
        with pytest.raises(LLMProtocolError, match=error_match):
            async for _ in service._adapt_responses_stream(fake_stream(), {}, model="openai/gpt-5.4"):
                pass

    @pytest.mark.asyncio
    async def test_text_delta_for_function_output_item_is_protocol_error(self):
        """A function-call output item must never emit output_text deltas."""

        async def fake_stream():
            yield SimpleNamespace(
                type="response.output_item.added",
                output_index=0,
                item={
                    "type": "function_call",
                    "call_id": "call_slack_1",
                    "id": "fc_slack_1",
                    "name": "slack_get_message",
                    "arguments": "",
                },
            )
            yield SimpleNamespace(
                type="response.output_text.delta",
                output_index=0,
                delta='to=slack_get_message {"channel":"C1"}',
            )

        service = LiteLLMService(enable_cost_tracking=False)
        with pytest.raises(LLMProtocolError, match="non-message output item"):
            async for _ in service._adapt_responses_stream(
                fake_stream(),
                {},
                expected_tool_names={"slack_get_message"},
                model="openai/gpt-5.4",
            ):
                pass

    @pytest.mark.asyncio
    async def test_tool_call_dict_item_merges_call_id_after_argument_deltas(self):
        """Raw dict items from LiteLLM fallback still produce the real Responses API call_id."""

        async def fake_stream():
            yield SimpleNamespace(
                type="response.function_call_arguments.delta",
                output_index=0,
                item_id="fc_123",
                delta='{"city":',
            )
            yield SimpleNamespace(
                type="response.function_call_arguments.delta",
                output_index=0,
                item_id="fc_123",
                delta='"Paris"}',
            )
            yield SimpleNamespace(
                type="response.output_item.added",
                output_index=0,
                item={
                    "type": "function_call",
                    "call_id": "call_abc",
                    "id": "fc_123",
                    "name": "get_weather",
                    "arguments": "",
                },
            )
            yield SimpleNamespace(
                type="response.function_call_arguments.done",
                output_index=0,
                item_id="fc_123",
                arguments='{"city":"Paris"}',
            )
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_dict_item", output=[]),
            )

        service = LiteLLMService(enable_cost_tracking=False)
        meta: dict = {}
        chunks = []
        async for chunk in service._adapt_responses_stream(fake_stream(), meta):
            chunks.append(chunk)

        assert len(chunks) == 1
        tc = chunks[0].choices[0].delta.tool_calls[0]
        assert tc.id == "call_abc"
        assert tc.function.name == "get_weather"
        assert tc.function.arguments == '{"city":"Paris"}'

    @pytest.mark.asyncio
    async def test_reasoning_summary_from_native_format(self):
        """Native providers surface reasoning as summary[].text in response.completed."""

        async def fake_stream():
            yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta="Four")
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(
                    id="resp_789",
                    output=[
                        SimpleNamespace(
                            type="reasoning",
                            summary=[SimpleNamespace(text="This is simple arithmetic.")],
                            content=[],
                        ),
                        SimpleNamespace(type="message", content=[]),
                    ],
                    usage=SimpleNamespace(input_tokens=5, output_tokens=1, total_tokens=6),
                ),
            )

        service = LiteLLMService(enable_cost_tracking=False)
        meta: dict = {}
        async for _ in service._adapt_responses_stream(fake_stream(), meta):
            pass

        assert meta["reasoning_summary"] == "This is simple arithmetic."

    @pytest.mark.asyncio
    async def test_empty_reasoning_item_without_summary_does_not_abort_stream(self):
        """Providers may emit hidden reasoning items without public summary text."""

        async def fake_stream():
            yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta="Done")
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(
                    id="resp_empty_reasoning",
                    output=[
                        SimpleNamespace(type="reasoning", summary=[], content=[]),
                        SimpleNamespace(type="message", content=[]),
                    ],
                ),
            )

        service = LiteLLMService(enable_cost_tracking=False)
        meta: dict = {}
        chunks = []
        async for chunk in service._adapt_responses_stream(fake_stream(), meta):
            chunks.append(chunk)

        assert chunks[0].choices[0].delta.content == "Done"
        assert meta["response_id"] == "resp_empty_reasoning"
        assert "reasoning_summary" not in meta

    @pytest.mark.asyncio
    async def test_unsupported_reasoning_payload_still_raises(self):
        """Non-empty unknown reasoning payloads should still surface provider drift."""

        async def fake_stream():
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(
                    id="resp_bad_reasoning",
                    output=[SimpleNamespace(type="reasoning", summary=[SimpleNamespace(value="unknown")])],
                ),
            )

        service = LiteLLMService(enable_cost_tracking=False)
        with pytest.raises(ValueError, match="provider shape regression"):
            async for _ in service._adapt_responses_stream(fake_stream(), {}):
                pass

    @pytest.mark.asyncio
    async def test_reasoning_summary_from_bridge_format(self):
        """LiteLLM bridge surfaces reasoning as content[].text (not summary)."""

        async def fake_stream():
            yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta="Four")
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(
                    id="resp_bridge",
                    output=[
                        SimpleNamespace(
                            type="reasoning",
                            content=[SimpleNamespace(type="output_text", text="Step by step: 2+2=4.")],
                        ),
                        SimpleNamespace(type="message", content=[]),
                    ],
                ),
            )

        service = LiteLLMService(enable_cost_tracking=False)
        meta: dict = {}
        async for _ in service._adapt_responses_stream(fake_stream(), meta):
            pass

        assert meta["reasoning_summary"] == "Step by step: 2+2=4."

    @pytest.mark.asyncio
    async def test_reasoning_deltas_surfaced_as_reasoning_content(self):
        """Bridge emits reasoning_summary_text.delta events as delta.reasoning_content."""

        async def fake_stream():
            yield SimpleNamespace(type="response.reasoning_summary_text.delta", delta="Think")
            yield SimpleNamespace(type="response.reasoning_summary_text.delta", delta="ing...")
            yield SimpleNamespace(
                type="response.output_text.delta",
                output_index=0,
                delta="Answer",
            )
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_reason", output=[]),
            )

        service = LiteLLMService(enable_cost_tracking=False)
        meta: dict = {}
        chunks = []
        async for chunk in service._adapt_responses_stream(fake_stream(), meta):
            chunks.append(chunk)

        assert chunks[0].choices[0].delta.reasoning_content == "Think"
        assert chunks[1].choices[0].delta.reasoning_content == "ing..."
        assert chunks[2].choices[0].delta.content == "Answer"

    @pytest.mark.asyncio
    async def test_reasoning_text_deltas_surfaced_as_reasoning_content(self):
        """Native reasoning_text.delta events use the same hidden reasoning channel."""

        async def fake_stream():
            yield SimpleNamespace(type="response.reasoning_text.delta", delta="Plan")
            yield SimpleNamespace(type="response.reasoning_text.done")
            yield SimpleNamespace(type="response.completed", response=SimpleNamespace(id="resp_reason_text", output=[]))

        service = LiteLLMService(enable_cost_tracking=False)
        chunks = []
        async for chunk in service._adapt_responses_stream(fake_stream(), {}, model="openai/gpt-5.4"):
            chunks.append(chunk)

        assert [chunk.choices[0].delta.reasoning_content for chunk in chunks] == ["Plan"]


# ---------------------------------------------------------------------------
# create_response() -- native chaining providers use aresponses(); others use chat completions
# ---------------------------------------------------------------------------


class TestCreateResponse:
    @pytest.mark.asyncio
    async def test_anthropic_routes_to_chat_completions(self):
        """Anthropic bypasses the Responses API bridge and calls acompletion().

        LiteLLM's Responses→Messages bridge drops Anthropic ``thinking_blocks``
        on the input side, which silently downgrades extended thinking after
        turn 1. The native chat-completions adapter round-trips them
        correctly, so non-``previous_response_id`` providers dispatch there.
        """
        service = LiteLLMService(enable_cost_tracking=False)
        resolved_model = SimpleNamespace(model="anthropic/claude-sonnet-4-6")
        resolve_tenant_model = AsyncMock(return_value=resolved_model)

        async def fake_stream():
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content="hello", tool_calls=None), finish_reason=None)]
            )

        meta: dict = {}
        with (
            patch("framework.llm.litellm_service.litellm") as mock_litellm,
            patch("framework.llm.litellm_service.resolve_tenant_model", new=resolve_tenant_model),
            patch(
                "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
                new=AsyncMock(return_value=_resolved_credentials()),
            ),
            patch(
                "framework.llm.litellm_service.admit_llm_request",
                new=AsyncMock(return_value=SimpleNamespace(has_reservations=False)),
            ),
            patch("framework.llm.litellm_service.install_shared_http_client"),
            patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
            patch("framework.llm.litellm_service.build_input_data", return_value=[]),
            patch("framework.llm.litellm_service.annotation_context"),
            patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock(span=SimpleNamespace())),
            patch("framework.llm.litellm_service.finish_llm_span"),
            patch("framework.llm.litellm_service.annotate_llmobs_span"),
            patch("framework.llm.litellm_service.start_span"),
            patch("framework.llm.litellm_service.record_llm_usage_event", new=AsyncMock()),
            patch("framework.llm.litellm_service._emit_llm_histograms_async"),
        ):
            mock_litellm.acompletion = AsyncMock(return_value=fake_stream())
            mock_litellm.aresponses = AsyncMock()

            stream = await service.create_response(
                messages=[{"role": "user", "content": "hi"}],
                model="anthropic/claude-sonnet-4-6",
                temperature=0.7,
                stream=True,
                max_tokens=200,
                top_p=0.8,
                frequency_penalty=0.1,
                presence_penalty=0.2,
                stop=["STOP"],
                seed=123,
                response_metadata=meta,
            )

            content = ""
            async for chunk in stream:
                if hasattr(chunk, "choices") and chunk.choices:
                    delta_content = getattr(chunk.choices[0].delta, "content", None)
                    if delta_content:
                        content += delta_content

            mock_litellm.acompletion.assert_called_once()
            mock_litellm.aresponses.assert_not_called()
            resolve_tenant_model.assert_awaited_once()
            call_kwargs = mock_litellm.acompletion.call_args[1]
            assert call_kwargs["model"] == "anthropic/claude-sonnet-4-6"
            assert call_kwargs["max_tokens"] == 200
            assert call_kwargs["top_p"] == 0.8
            assert call_kwargs["frequency_penalty"] == 0.1
            assert call_kwargs["presence_penalty"] == 0.2
            assert call_kwargs["stop"] == ["STOP"]
            assert call_kwargs["seed"] == 123

    @pytest.mark.asyncio
    @pytest.mark.parametrize("model", ["openrouter/openai/gpt-5.4-nano", "openrouter/anthropic/claude-sonnet-4.6"])
    async def test_openrouter_routes_to_chat_completions_and_never_aresponses(self, model):
        """OpenRouter is chat-only: create_response falls back to acompletion()."""
        service = LiteLLMService(enable_cost_tracking=False)
        resolved_model = SimpleNamespace(model=model)
        resolve_tenant_model = AsyncMock(return_value=resolved_model)

        async def fake_stream():
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content="hello", tool_calls=None), finish_reason=None)]
            )
            yield SimpleNamespace(
                choices=[],
                usage=SimpleNamespace(prompt_tokens=0, completion_tokens=0, cost=0),
            )

        meta: dict = {"previous_response_id": "resp_prev"}
        with (
            patch("framework.llm.litellm_service.litellm") as mock_litellm,
            patch("framework.llm.litellm_service.resolve_tenant_model", new=resolve_tenant_model),
            patch(
                "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
                new=AsyncMock(return_value=_resolved_credentials()),
            ),
            patch(
                "framework.llm.litellm_service.admit_llm_request",
                new=AsyncMock(return_value=None),
            ),
            patch("framework.llm.litellm_service.install_shared_http_client"),
            patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
            patch("framework.llm.litellm_service.build_input_data", return_value=[]),
            patch("framework.llm.litellm_service.annotation_context"),
            patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock(span=SimpleNamespace())),
            patch("framework.llm.litellm_service.finish_llm_span"),
            patch("framework.llm.litellm_service.annotate_llmobs_span"),
            patch("framework.llm.litellm_service.start_span"),
            patch("framework.llm.litellm_service.record_llm_usage_event", new=AsyncMock()),
            patch("framework.llm.litellm_service._emit_llm_histograms_async"),
        ):
            mock_litellm.acompletion = AsyncMock(return_value=fake_stream())
            mock_litellm.aresponses = AsyncMock()

            stream = await service.create_response(
                messages=[{"role": "system", "content": "Stable instructions."}, {"role": "user", "content": "hi"}],
                tools=[SLACK_GET_MESSAGE_TOOL],
                model=model,
                temperature=0.7,
                stream=True,
                max_tokens=200,
                response_metadata=meta,
            )

            content = ""
            async for chunk in stream:
                if hasattr(chunk, "choices") and chunk.choices:
                    delta_content = getattr(chunk.choices[0].delta, "content", None)
                    if delta_content:
                        content += delta_content

            mock_litellm.acompletion.assert_called_once()
            mock_litellm.aresponses.assert_not_called()
            resolve_tenant_model.assert_awaited_once()
            call_kwargs = mock_litellm.acompletion.call_args.kwargs
            assert call_kwargs["model"] == model
            assert call_kwargs["stream"] is True
            assert call_kwargs["stream_options"] == {"include_usage": True}
            assert "previous_response_id" not in call_kwargs
            assert "response_id" not in meta
            assert content == "hello"
            if model.startswith("openrouter/anthropic/"):
                from litellm.llms.openrouter.chat.transformation import OpenrouterConfig

                body = OpenrouterConfig().transform_request(
                    model=model.removeprefix("openrouter/"),
                    messages=call_kwargs["messages"],
                    optional_params={"tools": call_kwargs["tools"]},
                    litellm_params={},
                    headers={},
                )
                assert body["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}
                assert body["tools"][-1]["cache_control"] == {"type": "ephemeral"}
            else:
                assert call_kwargs["messages"][0]["content"] == "Stable instructions."
                assert "cache_control" not in call_kwargs["tools"][-1]

    @pytest.mark.asyncio
    async def test_chat_completion_public_text_protocol_leak_fails_at_llm_boundary(self):
        """Chat-completion streams get the same public-text channel validation."""
        service = LiteLLMService(enable_cost_tracking=False)

        async def fake_stream():
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            content='analysis to=slack_get_message 尚度json{"channel":"C1"}',
                            tool_calls=None,
                        ),
                        finish_reason=None,
                    )
                ]
            )

        with patch("framework.llm.litellm_service.litellm") as mock_litellm:
            mock_litellm.acompletion = AsyncMock(return_value=fake_stream())
            mock_litellm.aresponses = AsyncMock()

            stream = await service.create_response(
                messages=[{"role": "user", "content": "hi"}],
                model="anthropic/claude-sonnet-4-6",
                temperature=0.7,
                stream=True,
                tools=[SLACK_GET_MESSAGE_TOOL],
                response_metadata={},
            )

            with pytest.raises(LLMProtocolError, match="public assistant text"):
                async for _ in stream:
                    pass

    @pytest.mark.asyncio
    async def test_chat_completion_public_text_protocol_split_across_deltas_fails_before_visible_content(self):
        """Chat-completion public text validation must handle provider chunk boundaries."""
        service = LiteLLMService(enable_cost_tracking=False)

        async def fake_stream():
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content="analysis to=", tool_calls=None),
                        finish_reason=None,
                    )
                ]
            )
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            content='slack_get_message {"channel":"C1"}',
                            tool_calls=None,
                        ),
                        finish_reason=None,
                    )
                ]
            )

        with patch("framework.llm.litellm_service.litellm") as mock_litellm:
            mock_litellm.acompletion = AsyncMock(return_value=fake_stream())
            mock_litellm.aresponses = AsyncMock()

            stream = await service.create_response(
                messages=[{"role": "user", "content": "hi"}],
                model="anthropic/claude-sonnet-4-6",
                temperature=0.7,
                stream=True,
                tools=[SLACK_GET_MESSAGE_TOOL],
                response_metadata={},
            )

            visible_content = []
            with pytest.raises(LLMProtocolError, match="public assistant text"):
                async for chunk in stream:
                    visible_content.append(chunk.choices[0].delta.content or "")

        assert visible_content == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("text", ["analysis to=", "[", "[System:"])
    async def test_chat_completion_buffered_public_text_flushes_on_terminal_chunk(self, text):
        """Withheld safe text must not be emitted after the provider terminal chunk."""
        service = LiteLLMService(enable_cost_tracking=False)

        async def fake_stream():
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content=text, tool_calls=None),
                        finish_reason=None,
                    )
                ]
            )
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content=None, tool_calls=None),
                        finish_reason="stop",
                    )
                ]
            )

        with patch("framework.llm.litellm_service.litellm") as mock_litellm:
            mock_litellm.acompletion = AsyncMock(return_value=fake_stream())
            mock_litellm.aresponses = AsyncMock()

            stream = await service.create_response(
                messages=[{"role": "user", "content": "hi"}],
                model="anthropic/claude-sonnet-4-6",
                temperature=0.7,
                stream=True,
                tools=[SLACK_GET_MESSAGE_TOOL],
                response_metadata={},
            )

            chunks = [chunk async for chunk in stream]

        assert [(chunk.choices[0].delta.content, chunk.choices[0].finish_reason) for chunk in chunks] == [
            (text, "stop")
        ]

    @pytest.mark.asyncio
    async def test_chat_completion_harmless_to_marker_streams_without_buffering_until_end(self):
        """Chat-completion public text validation should not buffer marker-shaped prose."""
        service = LiteLLMService(enable_cost_tracking=False)

        async def fake_stream():
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content="what", tool_calls=None),
                        finish_reason=None,
                    )
                ]
            )
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            content=" goto=slack_get_message",
                            tool_calls=None,
                        ),
                        finish_reason=None,
                    )
                ]
            )

        with patch("framework.llm.litellm_service.litellm") as mock_litellm:
            mock_litellm.acompletion = AsyncMock(return_value=fake_stream())
            mock_litellm.aresponses = AsyncMock()

            stream = await service.create_response(
                messages=[{"role": "user", "content": "hi"}],
                model="anthropic/claude-sonnet-4-6",
                temperature=0.7,
                stream=True,
                tools=[SLACK_GET_MESSAGE_TOOL],
                response_metadata={},
            )

            visible_content = []
            async for chunk in stream:
                visible_content.append(chunk.choices[0].delta.content or "")

        assert visible_content == [
            "what",
            " goto=slack_get_message",
        ]

    @pytest.mark.asyncio
    async def test_chat_completion_completed_non_tool_prefix_streams_without_buffering_until_end(self):
        """Chat-completion should not buffer a complete non-tool token that prefixes a tool name."""
        service = LiteLLMService(enable_cost_tracking=False)

        async def fake_stream():
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content="I am going to=slack ", tool_calls=None),
                        finish_reason=None,
                    )
                ]
            )
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            content="without naming a tool.",
                            tool_calls=None,
                        ),
                        finish_reason=None,
                    )
                ]
            )

        with patch("framework.llm.litellm_service.litellm") as mock_litellm:
            mock_litellm.acompletion = AsyncMock(return_value=fake_stream())
            mock_litellm.aresponses = AsyncMock()

            stream = await service.create_response(
                messages=[{"role": "user", "content": "hi"}],
                model="anthropic/claude-sonnet-4-6",
                temperature=0.7,
                stream=True,
                tools=[SLACK_GET_MESSAGE_TOOL],
                response_metadata={},
            )

            visible_content = []
            async for chunk in stream:
                visible_content.append(chunk.choices[0].delta.content or "")

        assert visible_content == [
            "I am going to=slack ",
            "without naming a tool.",
        ]

    @pytest.mark.asyncio
    async def test_anthropic_thinking_blocks_round_trip_through_chat_completions(self):
        """Signed Anthropic ``thinking_blocks`` on assistant history are
        forwarded to LiteLLM's chat-completions adapter verbatim.

        LiteLLM's native Anthropic adapter lifts ``thinking_blocks`` into the
        Messages API ``content`` array, so signatures survive the round-trip
        and extended thinking stays enabled on turn 2+.
        """
        service = LiteLLMService(enable_cost_tracking=False)

        async def fake_stream():
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content="ok", tool_calls=None), finish_reason="stop")]
            )

        with patch("framework.llm.litellm_service.litellm") as mock_litellm:
            mock_litellm.acompletion = AsyncMock(return_value=fake_stream())
            mock_litellm.aresponses = AsyncMock()

            thinking_block = {
                "type": "thinking",
                "thinking": "I should inspect Salesforce before querying.",
                "signature": "Eq0BCkg...",
            }

            stream = await service.create_response(
                messages=[
                    {
                        "role": "assistant",
                        "content": "",
                        "reasoning_content": "I should inspect Salesforce before querying.",
                        "thinking_blocks": [thinking_block],
                        # Every message carrying signed blocks names the model
                        # that signed them; the dispatch fence drops the rest.
                        "reasoning_provenance": {"model": "anthropic/claude-sonnet-4-6"},
                        "tool_calls": [
                            {
                                "id": "call_salesforce_1",
                                "type": "function",
                                "function": {
                                    "name": "query_salesforce",
                                    "arguments": '{"soql":"SELECT Id FROM Account LIMIT 1"}',
                                },
                            }
                        ],
                    }
                ],
                model="anthropic/claude-sonnet-4-6",
                temperature=0.7,
                stream=True,
                tools=[
                    {
                        "type": "function",
                        "function": {
                            "name": "query_salesforce",
                            "description": "Run a SOQL query",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    }
                ],
                response_metadata={},
            )
            async for _ in stream:
                pass

            mock_litellm.acompletion.assert_called_once()
            mock_litellm.aresponses.assert_not_called()
            call_kwargs = mock_litellm.acompletion.call_args[1]
            assistant_msgs = [m for m in call_kwargs["messages"] if m.get("role") == "assistant"]
            assert len(assistant_msgs) == 1
            assert assistant_msgs[0]["thinking_blocks"] == [thinking_block]
            assert "reasoning_content" not in assistant_msgs[0]

    @pytest.mark.asyncio
    async def test_openai_calls_aresponses(self):
        """OpenAI models also call aresponses()."""
        service = LiteLLMService(enable_cost_tracking=False)

        async def fake_stream():
            yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta="ok")
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(
                    id="resp_test",
                    output=[],
                ),
            )

        meta: dict = {}
        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            stream = await service.create_response(
                messages=[
                    {"role": "user", "content": "lookup"},
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "lookup", "arguments": "{}"},
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "call_1",
                        "content": "result",
                        CACHED_TOOL_RESULT_KEY: {"cache_id": "cr_summary123"},
                    },
                    {"role": "user", "content": "continue"},
                ],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=True,
                tools=[
                    {
                        "type": "function",
                        "function": {
                            "name": "lookup",
                            "description": "Look up a value",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    }
                ],
                response_metadata=meta,
                request_timeout=240,
            )
            chunks = []
            async for chunk in stream:
                chunks.append(chunk)

            mock_litellm.aresponses.assert_called_once()
            assert CACHED_TOOL_RESULT_KEY not in json.dumps(mock_litellm.aresponses.call_args.kwargs["input"])
            assert mock_litellm.aresponses.call_args.kwargs["timeout"] == 240
            assert mock_litellm.aresponses.call_args.kwargs["context_management"] == [
                {"type": "compaction", "compact_threshold": 945_000}
            ]
            assert any(
                getattr(c.choices[0].delta, "content", None) == "ok"
                for c in chunks
                if hasattr(c, "choices") and c.choices
            )

    @pytest.mark.asyncio
    async def test_xai_chained_responses_do_not_claim_openai_native_compaction(self):
        # The subject is the request shape, not settlement. xAI requires an
        # exact provider cost receipt, which this hand-built stream has no way
        # to carry, so cost tracking is off rather than faked.
        service = LiteLLMService(enable_cost_tracking=False)

        async def fake_stream():
            yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta="ok")
            yield SimpleNamespace(type="response.completed", response=SimpleNamespace(id="resp_xai", output=[]))

        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            stream = await service.create_response(
                messages=[{"role": "user", "content": "hello"}],
                model="xai/grok-4",
                temperature=0.7,
                stream=True,
            )
            async for _ in stream:
                pass

            assert "context_management" not in mock_litellm.aresponses.call_args.kwargs

    @pytest.mark.asyncio
    async def test_openai_native_compaction_requires_registered_context_window(self):
        service = LiteLLMService(enable_cost_tracking=False)

        with (
            patch("framework.llm.litellm_service.get_model_context_window", return_value=None),
            pytest.raises(LLMProtocolError, match="requires a known context window"),
        ):
            await service.create_response(
                messages=[{"role": "user", "content": "hello"}],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=True,
            )

    @pytest.mark.asyncio
    async def test_non_stream_response_uses_the_shared_handler_selected_after_governance(self):
        """Credential/capacity waits must not leave the provider call holding a stale handler."""
        service = LiteLLMService(enable_cost_tracking=False)
        stale_handler = object()
        current_handler = {"value": stale_handler}
        replacement_handler = object()
        fake_result = SimpleNamespace(
            id="resp_xai",
            output_text="ok",
            output=[],
            usage=SimpleNamespace(input_tokens=1, output_tokens=1),
        )

        async def resolve_credentials(*_args, **_kwargs):
            current_handler["value"] = replacement_handler
            return _resolved_credentials()

        with (
            mocked_non_stream_responses(fake_result) as mock_litellm,
            patch(
                "framework.llm.litellm_service._resolve_cached_litellm_credentials",
                new=resolve_credentials,
            ),
            patch(
                "framework.llm.litellm_service._install_shared_http_client_for_request",
                side_effect=lambda *_args, **_kwargs: current_handler["value"],
            ),
        ):
            await service.create_response(
                messages=[{"role": "user", "content": "hi"}],
                model="xai/grok-4",
                temperature=0.7,
                stream=False,
                response_metadata={},
            )

        assert mock_litellm.aresponses.call_args.kwargs["client"] is replacement_handler

    @pytest.mark.asyncio
    async def test_stream_retry_reacquires_the_shared_responses_handler(self):
        """A pool rebuilt after one failed open must be used by the next provider attempt."""
        service = LiteLLMService(enable_cost_tracking=False)
        first_handler = object()
        current_handler = {"value": first_handler}
        replacement_handler = object()

        async def fake_stream():
            yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta="ok")
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_test", output=[]),
            )

        async def reopen_after_pool_rebuild(open_fn, *, response_metadata=None):  # noqa: ARG001
            try:
                return await open_fn()
            except OSError:
                current_handler["value"] = replacement_handler
                return await open_fn()

        with (
            patch("framework.llm.litellm_service._litellm_any") as mock_litellm,
            patch.object(service, "_open_stream_with_retry", new=reopen_after_pool_rebuild),
            patch(
                "framework.llm.litellm_service._install_shared_http_client_for_request",
                side_effect=lambda *_args, **_kwargs: current_handler["value"],
            ),
        ):
            mock_litellm.aresponses = AsyncMock(side_effect=[OSError("connection dropped"), fake_stream()])
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            stream = await service.create_response(
                messages=[{"role": "user", "content": "hi"}],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=True,
                response_metadata={},
            )
            async for _ in stream:
                pass

        assert [call.kwargs["client"] for call in mock_litellm.aresponses.call_args_list] == [
            first_handler,
            replacement_handler,
        ]

    @pytest.mark.asyncio
    async def test_max_tokens_maps_to_max_output_tokens_on_responses_path(self):
        """max_tokens maps to Responses and an omitted value gets the finite hard-stop default."""
        service = LiteLLMService(enable_cost_tracking=False)

        def fake_stream():
            async def _stream():
                yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta="ok")
                yield SimpleNamespace(
                    type="response.completed",
                    response=SimpleNamespace(id="resp_test", output=[]),
                )

            return _stream()

        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock(side_effect=lambda **_kw: fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60

            stream = await service.create_response(
                messages=[{"role": "user", "content": "hi"}],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=True,
                max_tokens=2048,
                response_metadata={},
            )
            async for _ in stream:
                pass

            assert mock_litellm.aresponses.call_args.kwargs["max_output_tokens"] == 2048

            stream = await service.create_response(
                messages=[{"role": "user", "content": "hi"}],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=True,
                max_tokens=None,
                response_metadata={},
            )
            async for _ in stream:
                pass

            assert mock_litellm.aresponses.call_args.kwargs["max_output_tokens"] == 128_000

    @pytest.mark.asyncio
    async def test_previous_response_id_with_user_follow_up_sends_latest_user(self):
        """User follow-up with previous_response_id sends only the latest user content."""
        service = LiteLLMService(enable_cost_tracking=False)

        async def fake_stream():
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_chain", output=[]),
            )

        with (
            patch("framework.llm.litellm_service._litellm_any") as mock_litellm,
            patch("framework.llm.litellm_service.record_llm_request_snapshot", new=AsyncMock()) as snapshot,
        ):
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            stream = await service.create_response(
                messages=[
                    {"role": MessageRole.SYSTEM, "content": "Be helpful"},
                    {"role": MessageRole.USER, "content": "first question"},
                    {"role": MessageRole.ASSISTANT, "content": "first answer"},
                    {"role": MessageRole.USER, "content": "follow-up"},
                ],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=True,
                response_metadata={"previous_response_id": "resp_prev"},
            )
            async for _ in stream:
                pass

            call_kwargs = mock_litellm.aresponses.call_args[1]
            assert call_kwargs["previous_response_id"] == "resp_prev"
            assert type(call_kwargs["input"][0]["role"]) is str
            assert call_kwargs["input"] == [
                {
                    "role": "user",
                    "content": "follow-up",
                }
            ]
            provider_request = snapshot.await_args.kwargs["params"]["provider_request"]
            assert provider_request["previous_response_id"] == "resp_prev"
            assert provider_request["input"] == call_kwargs["input"]

    @pytest.mark.asyncio
    async def test_full_history_responses_snapshot_records_the_wire_payload(self):
        """A non-chained Responses call still records what it sent.

        The snapshot blob holds the chat-shaped ``messages`` the caller passed;
        ``input`` is the Responses-API translation of it. They are not the same
        bytes, so dropping ``input``/``tools`` from the recorded provider
        request as "already blob-backed" lost the only copy of the wire form.
        """
        service = LiteLLMService(enable_cost_tracking=False)

        async def fake_stream():
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_full", output=[]),
            )

        tools = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]

        with (
            patch("framework.llm.litellm_service._litellm_any") as mock_litellm,
            patch("framework.llm.litellm_service.record_llm_request_snapshot", new=AsyncMock()) as snapshot,
        ):
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            stream = await service.create_response(
                messages=[
                    {"role": MessageRole.SYSTEM, "content": "Be helpful"},
                    {"role": MessageRole.USER, "content": "first question"},
                ],
                model="openai/gpt-5.4",
                temperature=0.7,
                tools=tools,
                stream=True,
                response_metadata={},
            )
            async for _ in stream:
                pass

            call_kwargs = mock_litellm.aresponses.call_args[1]

            provider_request = snapshot.await_args.kwargs["params"]["provider_request"]
            assert provider_request["input"] == call_kwargs["input"]
            assert provider_request["tools"] == call_kwargs["tools"]
            assert provider_request["model"] == "openai/gpt-5.4"
            assert provider_request["stream"] is True
            assert snapshot.await_args.kwargs["tools"] == tools

    @pytest.mark.asyncio
    async def test_previous_response_id_ignored_for_non_native_provider(self):
        """Non-server-side providers (Anthropic, Gemini, ...) dispatch to
        chat completions and send full history. ``previous_response_id`` is
        ignored regardless of what the caller passes because those providers
        don't manage state server-side."""
        service = LiteLLMService(enable_cost_tracking=False)

        async def fake_stream():
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content=None, tool_calls=None), finish_reason="stop")]
            )

        with patch("framework.llm.litellm_service.litellm") as mock_litellm:
            mock_litellm.acompletion = AsyncMock(return_value=fake_stream())
            mock_litellm.aresponses = AsyncMock()

            stream = await service.create_response(
                messages=[
                    {"role": "user", "content": "first question"},
                    {"role": "assistant", "content": "first answer"},
                    {"role": "user", "content": "follow-up"},
                ],
                model="anthropic/claude-sonnet-4-6",
                temperature=0.7,
                stream=True,
                response_metadata={"previous_response_id": "resp_prev"},
            )
            async for _ in stream:
                pass

            mock_litellm.acompletion.assert_called_once()
            mock_litellm.aresponses.assert_not_called()
            call_kwargs = mock_litellm.acompletion.call_args[1]
            assert "previous_response_id" not in call_kwargs
            assert len(call_kwargs["messages"]) == 3

    @pytest.mark.asyncio
    async def test_previous_response_id_with_tool_results_sends_function_call_outputs(self):
        """Tool-continuation turns send trailing tool outputs as function_call_output items."""
        service = LiteLLMService(enable_cost_tracking=False)

        async def fake_stream():
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_chain", output=[]),
            )

        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            stream = await service.create_response(
                messages=[
                    {"role": "user", "content": "What is weather in Paris?"},
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_weather_1",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Paris"}',
                                },
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "call_weather_1",
                        "name": "get_weather",
                        "content": '{"city":"Paris","temp_f":72}',
                    },
                ],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=True,
                tools=[_tool_definition()],
                response_metadata={"previous_response_id": "resp_prev"},
            )
            async for _ in stream:
                pass

            call_kwargs = mock_litellm.aresponses.call_args[1]
            assert call_kwargs["previous_response_id"] == "resp_prev"
            assert call_kwargs["input"] == [
                {
                    "type": "function_call_output",
                    "call_id": "call_weather_1",
                    "output": '{"city":"Paris","temp_f":72}',
                }
            ]

    @pytest.mark.asyncio
    async def test_previous_response_id_with_only_tool_result_sends_function_call_output(self):
        """Minimal continuations can provide only the new tool output; all local messages are pending."""
        service = LiteLLMService(enable_cost_tracking=False)

        async def fake_stream():
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_chain", output=[]),
            )

        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            stream = await service.create_response(
                messages=[
                    {
                        "role": "tool",
                        "tool_call_id": "call_weather_1",
                        "name": "get_weather",
                        "content": '{"city":"Paris","temp_f":72}',
                    },
                ],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=True,
                tools=[_tool_definition()],
                response_metadata={"previous_response_id": "resp_prev"},
            )
            async for _ in stream:
                pass

            call_kwargs = mock_litellm.aresponses.call_args[1]
            assert call_kwargs["previous_response_id"] == "resp_prev"
            assert call_kwargs["input"] == [
                {
                    "type": "function_call_output",
                    "call_id": "call_weather_1",
                    "output": '{"city":"Paris","temp_f":72}',
                }
            ]

    @pytest.mark.asyncio
    async def test_previous_response_id_tool_results_with_trailing_user_message_sends_both(self):
        """A user message trailing tool results (sub-agent injection) must not
        displace the pending function_call_output items — both ship, in order."""
        service = LiteLLMService(enable_cost_tracking=False)

        async def fake_stream():
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_chain", output=[]),
            )

        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            stream = await service.create_response(
                messages=[
                    {"role": "user", "content": "What is weather in Paris?"},
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_weather_1",
                                "type": "function",
                                "function": {"name": "get_weather", "arguments": '{"city":"Paris"}'},
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "call_weather_1",
                        "name": "get_weather",
                        "content": '{"city":"Paris","temp_f":72}',
                    },
                    {"role": "user", "content": "Also compare it with London."},
                ],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=True,
                tools=[
                    {
                        "type": "function",
                        "function": {
                            "name": "get_weather",
                            "description": "Get weather",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    }
                ],
                response_metadata={"previous_response_id": "resp_prev"},
            )
            async for _ in stream:
                pass

            call_kwargs = mock_litellm.aresponses.call_args[1]
            assert call_kwargs["previous_response_id"] == "resp_prev"
            assert call_kwargs["input"] == [
                {
                    "type": "function_call_output",
                    "call_id": "call_weather_1",
                    "output": '{"city":"Paris","temp_f":72}',
                },
                {"role": "user", "content": "Also compare it with London."},
            ]

    @pytest.mark.asyncio
    async def test_previous_response_id_forced_final_sends_tool_outputs_steering_and_tool_choice_none(self):
        """The forced final turn on a chained conversation delivers pending tool
        outputs AND the wrap-up steering message, with tools attached and
        tool_choice="none"."""
        service = LiteLLMService(enable_cost_tracking=False)
        steering = "Your tool-calling budget is exhausted. Do not attempt further tool calls."

        async def fake_stream():
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_chain", output=[]),
            )

        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            stream = await service.create_response(
                messages=[
                    {"role": "user", "content": "Summarize my inbox"},
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_email_1",
                                "type": "function",
                                "function": {"name": "get_email", "arguments": '{"email_id":"bf93c464"}'},
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "call_email_1",
                        "name": "get_email",
                        "content": '{"subject":"Q3 pipeline"}',
                    },
                    {"role": "system", "content": steering},
                ],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=True,
                tools=[
                    {
                        "type": "function",
                        "function": {
                            "name": "get_email",
                            "description": "Fetch an email",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    }
                ],
                tool_choice="none",
                response_metadata={"previous_response_id": "resp_prev"},
            )
            async for _ in stream:
                pass

            call_kwargs = mock_litellm.aresponses.call_args[1]
            assert call_kwargs["previous_response_id"] == "resp_prev"
            assert call_kwargs["input"] == [
                {
                    "type": "function_call_output",
                    "call_id": "call_email_1",
                    "output": '{"subject":"Q3 pipeline"}',
                },
                {"role": "developer", "content": steering},
            ]
            assert call_kwargs["tool_choice"] == "none"
            assert [tool["name"] for tool in call_kwargs["tools"]] == ["get_email"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tools", (None, []))
    async def test_toolless_responses_request_with_pending_tool_history_raises(self, tools):
        """Replaying pending tool-call history with no tools is rejected before provider dispatch."""
        service = LiteLLMService(enable_cost_tracking=False)

        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock()

            with pytest.raises(ValueError, match="replays pending tool-call history but carries no tools"):
                await service.create_response(
                    messages=[
                        {"role": "user", "content": "read my email"},
                        {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_email_1",
                                    "type": "function",
                                    "function": {"name": "get_email", "arguments": "{}"},
                                }
                            ],
                        },
                        {"role": "tool", "tool_call_id": "call_email_1", "content": "{}"},
                    ],
                    model="openai/gpt-5.4",
                    temperature=0.7,
                    stream=True,
                    tools=tools,
                    response_metadata={},
                )

            mock_litellm.aresponses.assert_not_called()

    @pytest.mark.asyncio
    async def test_toolless_responses_request_with_completed_tool_history_dispatches(self):
        """Resolved older tool turns are historical context, not a pending tool continuation."""
        service = LiteLLMService(enable_cost_tracking=False)

        async def fake_stream():
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_done", output=[]),
            )

        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            stream = await service.create_response(
                messages=[
                    {"role": "user", "content": "read my email"},
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_email_1",
                                "type": "function",
                                "function": {"name": "get_email", "arguments": "{}"},
                            }
                        ],
                    },
                    {"role": "tool", "tool_call_id": "call_email_1", "content": '{"subject":"Done"}'},
                    {"role": "assistant", "content": "The email is handled."},
                    {"role": "user", "content": "Now answer without tools."},
                ],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=True,
                tools=[],
                response_metadata={},
            )
            async for _ in stream:
                pass

            call_kwargs = mock_litellm.aresponses.call_args[1]
            assert "tools" not in call_kwargs
            assert call_kwargs["input"][-2:] == [
                {"role": "assistant", "content": "The email is handled."},
                {"role": "user", "content": "Now answer without tools."},
            ]

    @pytest.mark.asyncio
    async def test_toolless_continuation_with_pending_tool_outputs_raises(self):
        """Pending function_call_output items on a chained continuation require tools."""
        service = LiteLLMService(enable_cost_tracking=False)

        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock()

            with pytest.raises(ValueError, match="replays pending tool-call history but carries no tools"):
                await service.create_response(
                    messages=[
                        {"role": "user", "content": "read my email"},
                        {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_email_1",
                                    "type": "function",
                                    "function": {"name": "get_email", "arguments": "{}"},
                                }
                            ],
                        },
                        {"role": "tool", "tool_call_id": "call_email_1", "content": "{}"},
                    ],
                    model="openai/gpt-5.4",
                    temperature=0.7,
                    stream=True,
                    response_metadata={"previous_response_id": "resp_prev"},
                )

            mock_litellm.aresponses.assert_not_called()

    @pytest.mark.asyncio
    async def test_toolless_chat_completions_dispatch_with_pending_tool_history_raises(self):
        """The chat-completions fallback (Anthropic/Gemini) gets the same
        request-layer invariant before dispatch."""
        service = LiteLLMService(enable_cost_tracking=False)

        with patch("framework.llm.litellm_service.litellm") as mock_litellm:
            mock_litellm.acompletion = AsyncMock()
            mock_litellm.aresponses = AsyncMock()

            with pytest.raises(ValueError, match="replays pending tool-call history but carries no tools"):
                await service.create_response(
                    messages=[
                        {"role": "user", "content": "read my email"},
                        {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_email_1",
                                    "type": "function",
                                    "function": {"name": "get_email", "arguments": "{}"},
                                }
                            ],
                        },
                        {"role": "tool", "tool_call_id": "call_email_1", "content": "{}"},
                    ],
                    model="anthropic/claude-sonnet-4-6",
                    temperature=0.7,
                    stream=True,
                    tools=[],
                    response_metadata={},
                )

            mock_litellm.acompletion.assert_not_called()
            mock_litellm.aresponses.assert_not_called()

    @pytest.mark.asyncio
    async def test_previous_response_id_normalizes_chat_user_content_parts_for_openai(self):
        """Continuation input for OpenAI gpt-5 normalizes chat content parts."""
        service = LiteLLMService(enable_cost_tracking=False)

        async def fake_stream():
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_prev_norm", output=[]),
            )

        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            stream = await service.create_response(
                messages=[
                    {"role": "assistant", "content": "first answer"},
                    {
                        "role": "user",
                        "content": [{"type": "text", "text": "follow-up with chat content part"}],
                    },
                ],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=True,
                response_metadata={"previous_response_id": "resp_prev"},
            )
            async for _ in stream:
                pass

            call_kwargs = mock_litellm.aresponses.call_args[1]
            assert call_kwargs["previous_response_id"] == "resp_prev"
            assert call_kwargs["input"] == [
                {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "follow-up with chat content part"}],
                }
            ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "provider_error_message",
        [
            "Response with id=resp_prev not found",
            "Previous response with id 'resp_prev' not found.",
        ],
    )
    async def test_previous_response_id_not_found_raises_specific_error(self, provider_error_message):
        """Missing chained response ids surface as invalid continuation pointers."""
        service = LiteLLMService(enable_cost_tracking=False)

        with (
            patch("framework.llm.litellm_service._litellm_any") as mock_litellm,
            patch("framework.llm.litellm_service.record_llm_usage_event", new_callable=AsyncMock) as usage_event,
        ):
            mock_litellm.aresponses = AsyncMock(side_effect=previous_response_not_found_error(provider_error_message))
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            with pytest.raises(InvalidPreviousResponseIdError) as exc_info:
                await service.create_response(
                    messages=[
                        {"role": "user", "content": "first question"},
                        {"role": "assistant", "content": "first answer"},
                        {"role": "user", "content": "follow-up"},
                    ],
                    model="xai/grok-4-1-fast-non-reasoning",
                    temperature=0.7,
                    stream=True,
                    response_metadata={"previous_response_id": "resp_prev"},
                )

        assert exc_info.value.previous_response_id == "resp_prev"
        assert exc_info.value.model == "xai/grok-4-1-fast-non-reasoning"
        usage_event.assert_awaited_once()
        usage_payload = usage_event.await_args.kwargs
        assert usage_payload["success"] is False
        assert usage_payload["metadata"]["stream"] is True
        assert usage_payload["metadata"]["invalid_previous_response_id"] is True

    @pytest.mark.asyncio
    async def test_previous_response_id_not_found_records_non_stream_failure_usage(self):
        """Non-stream stale continuations must settle the budget reservation before raising."""
        service = LiteLLMService(enable_cost_tracking=False)

        with (
            patch("framework.llm.litellm_service._litellm_any") as mock_litellm,
            patch("framework.llm.litellm_service.record_llm_usage_event", new_callable=AsyncMock) as usage_event,
        ):
            mock_litellm.aresponses = AsyncMock(
                side_effect=previous_response_not_found_error(
                    "request rejected",
                    body={
                        "code": "previous_response_not_found",
                        "message": "request rejected",
                        "param": "previous_response_id",
                        "type": "invalid_request_error",
                    },
                )
            )
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            with pytest.raises(InvalidPreviousResponseIdError):
                await service.create_response(
                    messages=[
                        {"role": "user", "content": "first question"},
                        {"role": "assistant", "content": "first answer"},
                        {"role": "user", "content": "follow-up"},
                    ],
                    model="xai/grok-4-1-fast-non-reasoning",
                    temperature=0.7,
                    stream=False,
                    response_metadata={"previous_response_id": "resp_prev"},
                )

        usage_event.assert_awaited_once()
        usage_payload = usage_event.await_args.kwargs
        assert usage_payload["success"] is False
        assert usage_payload["metadata"]["stream"] is False
        assert usage_payload["metadata"]["invalid_previous_response_id"] is True

    @pytest.mark.asyncio
    async def test_non_stream_cost_uses_effective_service_tier(self):
        """Responses API cost attribution uses the provider-reported tier when present."""
        service = LiteLLMService()
        fake_result = SimpleNamespace(
            id="resp_xai",
            model="grok-4",
            output=[],
            usage=SimpleNamespace(
                input_tokens=10,
                output_tokens=5,
                input_tokens_details=SimpleNamespace(cached_tokens=6),
                cost_in_usd_ticks=300_000_000,
            ),
            service_tier="default",
        )
        with (
            patch("framework.llm.litellm_service._litellm_any") as mock_litellm,
            patch(
                "framework.llm.litellm_service.resolve_tenant_model",
                new=AsyncMock(return_value=SimpleNamespace(model="xai/grok-4")),
            ),
            patch(
                "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
                new=AsyncMock(return_value=_resolved_credentials()),
            ),
            patch(
                "framework.llm.litellm_service.admit_llm_request",
                new=AsyncMock(return_value=None),
            ),
            patch("framework.llm.litellm_service.service_tier_for_model", return_value="flex"),
            patch("framework.llm.litellm_service.record_llm_usage_event", new_callable=AsyncMock) as usage_event,
            patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
            patch("framework.llm.litellm_service.finish_llm_span"),
            patch("framework.llm.litellm_service.annotate_llmobs_span"),
            patch("framework.llm.litellm_service.annotation_context"),
            patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
            patch("framework.llm.litellm_service.build_input_data", return_value=[]),
            patch("framework.llm.litellm_service.start_span"),
            patch("framework.llm.litellm_service._emit_llm_histograms_async") as emit_metrics,
            patch("framework.observability.metrics.MetricsClient.get"),
        ):
            mock_litellm.aresponses = AsyncMock(return_value=fake_result)
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            await service.create_response(
                messages=[{"role": "user", "content": "hi"}],
                model="xai/grok-4",
                temperature=0.7,
                stream=False,
                service_tier="priority",
                response_metadata={},
            )

        assert mock_litellm.aresponses.call_args.kwargs["service_tier"] == "flex"
        emitted_histograms = [call.kwargs["histograms"] for call in emit_metrics.call_args_list]
        assert any("llm.completion_seconds" in histograms for histograms in emitted_histograms)
        assert all("llm.ttft_seconds" not in histograms for histograms in emitted_histograms)
        usage_event.assert_awaited_once()
        pricing_basis = usage_event.await_args.kwargs["pricing_basis"]
        assert pricing_basis["requested_service_tier"] == "flex"
        assert pricing_basis["actual_service_tier"] == "default"
        assert pricing_basis["provider_reported_service_tier"] == "default"
        assert pricing_basis["service_tier_source"] == "provider"
        usage_payload = usage_event.await_args.kwargs
        assert usage_payload["cached_tokens"] == 6
        assert usage_payload["metadata"]["provider_response_model"] == "grok-4"
        assert usage_payload["metadata"]["provider_response_id"] == "resp_xai"
        assert "provider_usage" in usage_payload["metadata"]
        provider_usage = usage_payload["metadata"]["provider_usage"]
        assert provider_usage["input_tokens_details"]["cached_tokens"] == 6

    @pytest.mark.asyncio
    async def test_non_stream_responses_missing_exact_receipt_fails_closed(self):
        service = LiteLLMService()
        fake_result = SimpleNamespace(
            id="resp_xai_pending_receipt",
            output=[],
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
        )

        with (
            mocked_non_stream_responses(fake_result, attach_receipt=False),
            pytest.raises(ProviderCostReceiptMissingError),
        ):
            await service.create_response(
                messages=[{"role": "user", "content": "hi"}],
                model="xai/grok-4",
                temperature=0.7,
                stream=False,
                response_metadata={},
                tenant_id="tenant-123",
                usage_event_key="usage-response-pending-receipt",
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("receipt_case", ["malformed", "conflicting"])
    async def test_non_stream_responses_invalid_receipt_fails_without_zero_cost_usage(
        self,
        receipt_case,
    ):
        usage = SimpleNamespace(input_tokens=10, output_tokens=5, cost_in_usd_ticks="invalid")
        hidden_params = {}
        if receipt_case == "conflicting":
            usage.cost_in_usd_ticks = 10
            hidden_params = {
                "original_response": SimpleNamespace(
                    usage=SimpleNamespace(input_tokens=10, output_tokens=5, cost_in_usd_ticks=20)
                )
            }
        fake_result = SimpleNamespace(
            id=f"resp_xai_{receipt_case}_receipt",
            output=[],
            usage=usage,
            _hidden_params=hidden_params,
        )

        with (
            mocked_non_stream_responses(fake_result, attach_receipt=False),
            pytest.raises(ProviderCostReceiptMissingError),
        ):
            await LiteLLMService().create_response(
                messages=[{"role": "user", "content": "hi"}],
                model="xai/grok-4",
                temperature=0.7,
                stream=False,
                response_metadata={},
                tenant_id="tenant-123",
                usage_event_key=f"usage-response-invalid-{receipt_case}",
            )

    @pytest.mark.asyncio
    async def test_non_stream_responses_pricing_drift_uses_exact_provider_receipt(self):
        service = LiteLLMService()
        fake_result = SimpleNamespace(
            id="resp_xai",
            model="xai/grok-4-provider-drift",
            output=[],
            usage=SimpleNamespace(input_tokens=10, output_tokens=5, cost_in_usd_ticks=370_000_000),
        )

        with (
            patch("framework.llm.litellm_service._litellm_any") as mock_litellm,
            patch(
                "framework.llm.litellm_service.resolve_tenant_model",
                new=AsyncMock(return_value=SimpleNamespace(model="xai/grok-4")),
            ),
            patch(
                "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
                new=AsyncMock(return_value=_resolved_credentials()),
            ),
            patch(
                "framework.llm.litellm_service.admit_llm_request",
                new=AsyncMock(return_value=SimpleNamespace(has_reservations=False)),
            ),
            patch("framework.llm.litellm_service.record_llm_usage_event", new_callable=AsyncMock) as usage_event,
            patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
            patch("framework.llm.litellm_service.finish_llm_span"),
            patch("framework.llm.litellm_service.annotate_llmobs_span"),
            patch("framework.llm.litellm_service.annotation_context"),
            patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
            patch("framework.llm.litellm_service.build_input_data", return_value=[]),
            patch("framework.llm.litellm_service.start_span"),
            patch("framework.llm.litellm_service._emit_llm_histograms_async"),
            patch("framework.observability.metrics.MetricsClient.get"),
        ):
            mock_litellm.aresponses = AsyncMock(return_value=fake_result)
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            await service.create_response(
                messages=[{"role": "user", "content": "hi"}],
                model="xai/grok-4",
                temperature=0.7,
                stream=False,
                response_metadata={},
                tenant_id="tenant-123",
            )

        usage_event.assert_awaited_once()
        usage_payload = usage_event.await_args.kwargs
        assert usage_payload["success"] is True
        assert usage_payload["total_cost_usd"] == Decimal("0.037")
        assert usage_payload["pricing_basis"]["cost_source"] == "provider_reported_total"
        assert usage_payload["pricing_basis"]["provider_reported_cost_source"] == "usage.cost_in_usd_ticks"

    @pytest.mark.asyncio
    async def test_non_stream_responses_public_text_protocol_leak_fails_at_llm_boundary(self):
        service = LiteLLMService(enable_cost_tracking=False)
        fake_result = SimpleNamespace(
            id="resp_xai",
            output_text='analysis to=slack_get_message {"channel":"C1"}',
            output=[],
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
        )

        with (
            mocked_non_stream_responses(fake_result),
            pytest.raises(LLMProtocolError, match="public assistant text"),
        ):
            await service.create_response(
                messages=[{"role": "user", "content": "hi"}],
                model="xai/grok-4",
                temperature=0.7,
                stream=False,
                tools=[SLACK_GET_MESSAGE_TOOL],
                response_metadata={},
            )

    @pytest.mark.asyncio
    async def test_non_stream_responses_output_content_protocol_leak_fails_at_llm_boundary(self):
        service = LiteLLMService(enable_cost_tracking=False)
        fake_result = SimpleNamespace(
            id="resp_xai",
            output=[
                SimpleNamespace(
                    type="message",
                    content=[
                        SimpleNamespace(
                            type="output_text",
                            text='assistant to=slack_get_message {"channel":"C1"}',
                        )
                    ],
                )
            ],
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
        )

        with (
            mocked_non_stream_responses(fake_result),
            pytest.raises(LLMProtocolError, match="public assistant text"),
        ):
            await service.create_response(
                messages=[{"role": "user", "content": "hi"}],
                model="xai/grok-4",
                temperature=0.7,
                stream=False,
                tools=[SLACK_GET_MESSAGE_TOOL],
                response_metadata={},
            )

    @pytest.mark.asyncio
    async def test_non_stream_responses_invalid_output_text_type_fails_at_llm_boundary(self):
        service = LiteLLMService(enable_cost_tracking=False)
        fake_result = SimpleNamespace(
            id="resp_xai",
            output_text={"text": "hello"},
            output=[],
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
        )

        with (
            mocked_non_stream_responses(fake_result),
            pytest.raises(LLMProtocolError, match="output_text must be a string"),
        ):
            await service.create_response(
                messages=[{"role": "user", "content": "hi"}],
                model="xai/grok-4",
                temperature=0.7,
                stream=False,
                tools=[SLACK_GET_MESSAGE_TOOL],
                response_metadata={},
            )

    @pytest.mark.parametrize(
        ("output", "error_match"),
        [
            ("not-a-list", "output must be a list"),
            ([SimpleNamespace(type="message", content="not-a-list")], "content must be a list"),
            ([SimpleNamespace(type="message", content=[SimpleNamespace(type="output_text")])], "string text"),
        ],
    )
    @pytest.mark.asyncio
    async def test_non_stream_responses_invalid_output_shape_fails_at_llm_boundary(self, output, error_match):
        service = LiteLLMService(enable_cost_tracking=False)
        fake_result = SimpleNamespace(
            id="resp_xai",
            output=output,
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
        )

        with (
            mocked_non_stream_responses(fake_result),
            pytest.raises(LLMProtocolError, match=error_match),
        ):
            await service.create_response(
                messages=[{"role": "user", "content": "hi"}],
                model="xai/grok-4",
                temperature=0.7,
                stream=False,
                tools=[SLACK_GET_MESSAGE_TOOL],
                response_metadata={},
            )

    @pytest.mark.asyncio
    async def test_create_response_releases_budget_when_credential_resolution_fails(self):
        service = LiteLLMService(enable_cost_tracking=False)
        context = SimpleNamespace(user_id="auth0|alice")
        with (
            patch(
                "framework.llm.litellm_service.resolve_tenant_model",
                new=AsyncMock(return_value=SimpleNamespace(model="openai/gpt-5.4")),
            ),
            patch(
                "framework.llm.litellm_service.admit_llm_request",
                new=AsyncMock(return_value=SimpleNamespace(has_reservations=False)),
            ),
            patch(
                "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
                new=AsyncMock(side_effect=RuntimeError("key lookup failed")),
            ),
            pytest.raises(RuntimeError, match="key lookup failed"),
        ):
            await service.create_response(
                messages=[{"role": "user", "content": "hi"}],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=False,
                context=context,
                tenant_id="tenant-123",
                response_metadata={},
            )

    @pytest.mark.asyncio
    async def test_stream_open_rate_limit_surfaces_typed_litellm_error(self):
        """A provider rate-limit on the stream-open path (the default path for
        OpenAI/xAI) must propagate as the typed litellm ``RateLimitError`` so
        ``retry_manager`` backoff and the ``app/asgi.py`` 429 mapping engage --
        not a flattened ``RuntimeError`` that matches no handler.
        """
        service = LiteLLMService(enable_cost_tracking=False)

        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock(
                side_effect=RateLimitError(
                    message="rate limit exceeded",
                    model="openai/gpt-5.4",
                    llm_provider="openai",
                )
            )
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"
            mock_litellm.modify_params = True

            with pytest.raises(RateLimitError):
                await service.create_response(
                    messages=[{"role": "user", "content": "hi"}],
                    model="openai/gpt-5.4",
                    temperature=0.7,
                    stream=True,
                )

    @pytest.mark.asyncio
    async def test_stream_open_context_window_surfaces_typed_litellm_error(self):
        """A provider context-window error on the stream-open path must
        propagate as the typed litellm ``ContextWindowExceededError`` so the
        agent's reactive history-trimming recovery (which catches that exact
        type) can engage instead of a hard failure.
        """
        service = LiteLLMService(enable_cost_tracking=False)

        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock(
                side_effect=ContextWindowExceededError(
                    message="context length exceeded",
                    model="openai/gpt-5.4",
                    llm_provider="openai",
                )
            )
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"
            mock_litellm.modify_params = True

            with pytest.raises(ContextWindowExceededError):
                await service.create_response(
                    messages=[{"role": "user", "content": "hi"}],
                    model="openai/gpt-5.4",
                    temperature=0.7,
                    stream=True,
                )

    @pytest.mark.asyncio
    async def test_mid_stream_rate_limit_surfaces_typed_litellm_error(self):
        """A provider rate-limit raised *while iterating* the response stream
        must also propagate as the typed litellm ``RateLimitError`` -- the
        stream metrics wrapper must not flatten it to ``RuntimeError``.
        """
        service = LiteLLMService(enable_cost_tracking=False)

        async def failing_stream():
            yield SimpleNamespace(
                type="response.created",
                response=SimpleNamespace(id="resp_mid", output=[]),
            )
            raise RateLimitError(
                message="rate limit exceeded mid-stream",
                model="openai/gpt-5.4",
                llm_provider="openai",
            )

        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock(return_value=failing_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"
            mock_litellm.modify_params = True

            stream = await service.create_response(
                messages=[{"role": "user", "content": "hi"}],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=True,
            )

            with pytest.raises(RateLimitError):
                async for _ in stream:
                    pass

    @pytest.mark.asyncio
    async def test_tools_converted_to_responses_api_format(self):
        """Tools in chat-completions format are flattened to Responses API format before calling aresponses()."""
        service = LiteLLMService(enable_cost_tracking=False)

        async def fake_stream():
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_tools", output=[]),
            )

        chat_completions_tools = [
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "Get weather for a city",
                    "parameters": {
                        "type": "object",
                        "properties": {"city": {"type": "string"}},
                        "required": ["city"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "search",
                    "description": "Search the web",
                    "parameters": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                    },
                },
            },
        ]

        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            stream = await service.create_response(
                messages=[{"role": "user", "content": "What is the weather in Paris?"}],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=True,
                tools=chat_completions_tools,
                tool_choice="auto",
            )
            async for _ in stream:
                pass

            call_kwargs = mock_litellm.aresponses.call_args[1]

            sent_tools = call_kwargs["tools"]
            assert len(sent_tools) == 2
            for tool in sent_tools:
                assert "function" not in tool, "Nested 'function' key must not be sent to Responses API"
                assert tool["type"] == "function"
                assert "name" in tool
                assert "description" in tool
                assert "parameters" in tool

            assert sent_tools[0]["name"] == "get_weather"
            assert sent_tools[1]["name"] == "search"
            assert call_kwargs["tool_choice"] == "auto"

    @pytest.mark.asyncio
    async def test_no_tools_omits_tools_param(self):
        """When no tools are provided, tools key is absent from aresponses() kwargs."""
        service = LiteLLMService(enable_cost_tracking=False)

        async def fake_stream():
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_notool", output=[]),
            )

        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            stream = await service.create_response(
                messages=[{"role": "user", "content": "Hi"}],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=True,
            )
            async for _ in stream:
                pass

            call_kwargs = mock_litellm.aresponses.call_args[1]
            assert "tools" not in call_kwargs
            assert "tool_choice" not in call_kwargs

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("model", "expected_top_p"),
        [
            ("openai/gpt-5.4", None),
            ("openai/gpt-5.4-mini", None),
            # GPT-5.5 also fixes temperature at 1.0; fixed-temperature support
            # does not imply Top P support.
            ("openai/gpt-5.5", None),
            ("openai/gpt-5.4-nano", 0.8),
        ],
    )
    async def test_responses_request_honors_code_owned_top_p_support(self, model, expected_top_p):
        """The outgoing Responses request honors the provider contract, not LiteLLM's stale capability map."""
        service = LiteLLMService(enable_cost_tracking=False)
        response_metadata: dict = {}

        async def fake_stream():
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_sampling", output=[]),
            )

        with (
            patch("framework.llm.litellm_service._litellm_any") as mock_litellm,
            patch("framework.observability.metrics.safe_increment") as mock_increment,
        ):
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            stream = await service.create_response(
                messages=[{"role": "user", "content": "Hi"}],
                model=model,
                temperature=1.0,
                top_p=0.8,
                stream=True,
                response_metadata=response_metadata,
            )
            async for _ in stream:
                pass

            call_kwargs = mock_litellm.aresponses.call_args.kwargs
            if expected_top_p is None:
                assert "temperature" not in call_kwargs
                assert "top_p" not in call_kwargs
                mock_increment.assert_called_once_with("llm.param_dropped", tags=["param:top_p", "provider:openai"])
                diagnostics = response_metadata["_trace_diagnostics"]["prepare_model_stream"]["fields"]
                assert diagnostics["omitted_top_p"] is True
                assert diagnostics["top_p_omission_reason"] == "model_capability"
            else:
                assert "temperature" not in call_kwargs
                assert call_kwargs["top_p"] == expected_top_p
                mock_increment.assert_not_called()

    @pytest.mark.asyncio
    async def test_responses_request_leaves_top_p_unset_when_no_override_is_requested(self):
        service = LiteLLMService(enable_cost_tracking=False)

        async def fake_stream():
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_default_sampling", output=[]),
            )

        with (
            patch("framework.llm.litellm_service._litellm_any") as mock_litellm,
            patch("framework.observability.metrics.safe_increment") as mock_increment,
        ):
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            stream = await service.create_response(
                messages=[{"role": "user", "content": "Hi"}],
                model="openai/gpt-5.4-nano",
                temperature=1.0,
                stream=True,
            )
            async for _ in stream:
                pass

            call_kwargs = mock_litellm.aresponses.call_args.kwargs
            assert "top_p" not in call_kwargs
            mock_increment.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("model", "supported_sampling_params", "expected_top_p"),
        [
            ("openai/discovered-empty", frozenset(), None),
            ("openai/discovered-malformed", frozenset(), None),
            ("openai/discovered-top-p", frozenset({"top_p"}), 0.8),
        ],
    )
    async def test_responses_request_fails_closed_for_unknown_and_discovered_sampling_metadata(
        self,
        model,
        supported_sampling_params,
        expected_top_p,
    ):
        """Only explicit discovered capability metadata may enable Top P."""
        service = LiteLLMService(enable_cost_tracking=False)
        spec = SimpleNamespace(
            supported_sampling_params=supported_sampling_params,
            min_temperature=0.0,
            max_temperature=2.0,
            transport="responses",
            reasoning_artifact="none",
            reasoning_display="none",
            native_compaction="openai_compact",
        )

        async def fake_stream():
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_discovered_sampling", output=[]),
            )

        with (
            patch("framework.llm.litellm_service._litellm_any") as mock_litellm,
            patch("framework.llm.litellm_service.get_model_spec", return_value=spec),
            patch("framework.llm.litellm_service.get_model_context_window", return_value=100_000),
            patch("framework.observability.metrics.safe_increment") as mock_increment,
        ):
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            stream = await service.create_response(
                messages=[{"role": "user", "content": "Hi"}],
                model=model,
                temperature=1.0,
                top_p=0.8,
                stream=True,
                max_tokens=2048,
                _resolved_model=SimpleNamespace(model=model),
            )
            async for _ in stream:
                pass

            call_kwargs = mock_litellm.aresponses.call_args.kwargs
            top_p_omission_calls = [
                call
                for call in mock_increment.call_args_list
                if call.args[0] == "llm.param_dropped" and call.kwargs["tags"][0] == "param:top_p"
            ]
            if expected_top_p is None:
                assert "top_p" not in call_kwargs
                assert len(top_p_omission_calls) == 1
                assert top_p_omission_calls[0].kwargs["tags"] == [
                    "param:top_p",
                    "provider:openai",
                ]
            else:
                assert call_kwargs["top_p"] == expected_top_p
                assert not top_p_omission_calls

    @pytest.mark.asyncio
    @pytest.mark.parametrize("model", ["openai/gpt-5.4-mini", "xai/grok-4.20-multi-agent-0309"])
    async def test_reasoning_params_use_canonical_responses_shape(self, model):
        """Native Responses calls use the provider's canonical reasoning object."""
        service = LiteLLMService(enable_cost_tracking=False)

        async def fake_stream():
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_reason", output=[]),
            )

        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            stream = await service.create_response(
                messages=[{"role": "user", "content": "think about this"}],
                model=model,
                temperature=0.7,
                stream=True,
                reasoning=ReasoningConfig.from_effort("low"),
            )
            async for _ in stream:
                pass

            call_kwargs = mock_litellm.aresponses.call_args[1]
            expected_reasoning = {"effort": "low"}
            if model.startswith("openai/"):
                expected_reasoning["summary"] = "auto"
            assert call_kwargs["reasoning"] == expected_reasoning
            assert "reasoning_effort" not in call_kwargs

    @pytest.mark.asyncio
    async def test_reasoning_effort_none_is_sent(self):
        """'none' is a valid Responses API value and must be sent when requested."""
        service = LiteLLMService(enable_cost_tracking=False)

        async def fake_stream():
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_none", output=[]),
            )

        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            stream = await service.create_response(
                messages=[{"role": "user", "content": "Hi"}],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=True,
                reasoning=ReasoningConfig.from_effort("none"),
            )
            async for _ in stream:
                pass

            call_kwargs = mock_litellm.aresponses.call_args[1]
            assert call_kwargs["reasoning"] == {"effort": "none", "summary": "auto"}
            assert "reasoning_effort" not in call_kwargs

    @pytest.mark.asyncio
    async def test_no_reasoning_effort_omits_reasoning_parameters(self):
        """Unset reasoning remains omitted instead of selecting a hidden default."""
        service = LiteLLMService(enable_cost_tracking=False)

        async def fake_stream():
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_default", output=[]),
            )

        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            stream = await service.create_response(
                messages=[{"role": "user", "content": "Hi"}],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=True,
            )
            async for _ in stream:
                pass

            call_kwargs = mock_litellm.aresponses.call_args[1]
            assert "reasoning" not in call_kwargs
            assert "reasoning_effort" not in call_kwargs

    @pytest.mark.parametrize(
        ("reasoning_effort", "expected_reasoning", "expected_mode"),
        [
            # An omitted intent stays omitted: there is nothing to protect.
            (None, None, "omitted"),
            # Low reasoning under a tiny output cap is disabled instead. Hidden
            # reasoning bills against max_output_tokens, so leaving it on
            # returns an empty response. gpt-5.4 supports "none", so this is a
            # value the model actually accepts, and the rewrite is reported in
            # the reasoning_disabled_reason diagnostic rather than hidden.
            ("low", {"effort": "none", "summary": "auto"}, "effort"),
        ],
    )
    @pytest.mark.asyncio
    async def test_low_reasoning_is_disabled_for_tiny_responses_output_budget(
        self, reasoning_effort, expected_reasoning, expected_mode
    ):
        service = LiteLLMService(enable_cost_tracking=False)

        async def fake_stream():
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_tiny_budget", output=[]),
            )

        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            response_metadata: dict = {}
            kwargs = (
                {"reasoning": ReasoningConfig.from_effort(reasoning_effort)} if reasoning_effort is not None else {}
            )
            stream = await service.create_response(
                messages=[{"role": "user", "content": "Keep this brief"}],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=True,
                max_tokens=96,
                response_metadata=response_metadata,
                **kwargs,
            )
            async for _ in stream:
                pass

            call_kwargs = mock_litellm.aresponses.call_args[1]
            assert call_kwargs["max_output_tokens"] == 96
            assert "reasoning_effort" not in call_kwargs
            if expected_reasoning is None:
                assert "reasoning" not in call_kwargs
            else:
                assert call_kwargs["reasoning"] == expected_reasoning
            fields = response_metadata["_trace_diagnostics"]["prepare_model_stream"]["fields"]
            assert fields["reasoning_mode"] == expected_mode
            # Telemetry reports the effort that was actually sent.
            assert fields.get("reasoning_effort") == (expected_reasoning or {}).get("effort")

    @pytest.mark.asyncio
    async def test_explicit_high_reasoning_survives_tiny_responses_output_budget(self):
        """The low-budget guard does not override stronger caller intent."""
        service = LiteLLMService(enable_cost_tracking=False)

        async def fake_stream():
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_tiny_explicit_reasoning", output=[]),
            )

        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            stream = await service.create_response(
                messages=[{"role": "user", "content": "Think carefully but keep it brief"}],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=True,
                max_tokens=96,
                reasoning=ReasoningConfig.from_effort("high"),
            )
            async for _ in stream:
                pass

            call_kwargs = mock_litellm.aresponses.call_args[1]
            assert call_kwargs["reasoning"] == {"effort": "high", "summary": "auto"}
            assert "reasoning_effort" not in call_kwargs

    @pytest.mark.asyncio
    async def test_sub_agent_no_reasoning_effort_omits_reasoning_params(self):
        """Unset sub-agent reasoning stays unset instead of inheriting chat defaults."""
        service = LiteLLMService(enable_cost_tracking=False)

        async def fake_stream():
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_sub_agent_default", output=[]),
            )

        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            stream = await service.create_response(
                messages=[{"role": "user", "content": "Hi"}],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=True,
            )
            async for _ in stream:
                pass

            call_kwargs = mock_litellm.aresponses.call_args[1]
            assert "reasoning" not in call_kwargs
            assert "reasoning_effort" not in call_kwargs

    @pytest.mark.asyncio
    async def test_no_reasoning_effort_omits_reasoning_params_for_non_reasoning_model(self):
        """The old omission contract still applies when the target model has no reasoning support."""
        service = LiteLLMService(enable_cost_tracking=False)

        async def fake_stream():
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(
                    id="resp_non_reasoning",
                    output=[],
                    usage=SimpleNamespace(input_tokens=0, output_tokens=0, cost_in_usd_ticks=0),
                ),
            )

        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            stream = await service.create_response(
                messages=[{"role": "user", "content": "Hi"}],
                model="xai/grok-4.20-non-reasoning",
                temperature=0.7,
                stream=True,
            )
            async for _ in stream:
                pass

            call_kwargs = mock_litellm.aresponses.call_args[1]
            assert "reasoning" not in call_kwargs
            assert "reasoning_effort" not in call_kwargs

    @pytest.mark.asyncio
    async def test_basic_prompt_no_tools_no_reasoning_succeeds(self):
        """Simplest possible prompt: no tools, no explicit reasoning. Must not crash."""
        service = LiteLLMService(enable_cost_tracking=False)

        async def fake_stream():
            yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta="Hello!")
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_basic", output=[]),
            )

        meta: dict = {}
        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            stream = await service.create_response(
                messages=[{"role": "user", "content": "Hi"}],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=True,
                response_metadata=meta,
            )

            content = ""
            async for chunk in stream:
                if hasattr(chunk, "choices") and chunk.choices:
                    delta_content = getattr(chunk.choices[0].delta, "content", None)
                    if delta_content:
                        content += delta_content

            assert content == "Hello!"
            assert meta["response_id"] == "resp_basic"
            call_kwargs = mock_litellm.aresponses.call_args[1]
            assert "tools" not in call_kwargs
            assert "tool_choice" not in call_kwargs


class TestCreateResponseLLMObs:
    @pytest.mark.asyncio
    async def test_responses_stream_handles_disabled_llmobs_payloads(self):
        service = LiteLLMService(enable_cost_tracking=False)
        service.enable_cost_tracking = False
        service.enable_token_counting = False

        async def fake_stream():
            yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta="Hello")
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(
                    id="resp_no_payloads",
                    output=[],
                    usage=SimpleNamespace(input_tokens=5, output_tokens=7, total_tokens=12),
                ),
            )

        fake_span = SimpleNamespace(set_tag=MagicMock(), set_tags=MagicMock(), set_metric=MagicMock())
        fake_llmobs_span = SimpleNamespace(span=fake_span)
        annotation_prompts = []

        @contextmanager
        def fake_annotation_context(*, prompt=None, tags=None):  # noqa: ARG001
            annotation_prompts.append(prompt)
            yield None

        @contextmanager
        def fake_resp_span(*args, **kwargs):  # noqa: ARG001
            yield SimpleNamespace(set_tag=MagicMock(), set_tags=MagicMock(), set_metric=MagicMock())

        with (
            patch("framework.llm.litellm_service._litellm_any") as mock_litellm,
            patch("framework.llm.litellm_service._llmobs_payloads_enabled", return_value=False),
            patch("framework.llm.litellm_service.build_prompt_metadata", side_effect=AssertionError("prompt built")),
            patch("framework.llm.litellm_service.build_input_data", side_effect=AssertionError("input built")),
            patch("framework.llm.litellm_service.annotation_context", side_effect=fake_annotation_context),
            patch("framework.llm.litellm_service.start_llm_span", return_value=fake_llmobs_span) as mock_start_llm_span,
            patch("framework.llm.litellm_service.annotate_llmobs_span"),
            patch("framework.llm.litellm_service.finish_llm_span"),
            patch("framework.llm.litellm_service.start_span", side_effect=fake_resp_span),
            patch("framework.llm.litellm_service.record_llm_usage_event", new=AsyncMock()),
            patch("framework.llm.litellm_service._emit_llm_histograms_async"),
            patch("framework.observability.metrics.MetricsClient.get"),
            patch(
                "framework.llm.litellm_service.resolve_tenant_model",
                new=AsyncMock(return_value=SimpleNamespace(model="openai/gpt-5.4-mini")),
            ),
            patch(
                "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
                new=AsyncMock(return_value=_resolved_credentials()),
            ),
            patch(
                "framework.llm.litellm_service.admit_llm_request",
                new=AsyncMock(return_value=None),
            ),
        ):
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            stream = await service.create_response(
                messages=[{"role": "user", "content": "Hi"}],
                model="openai/gpt-5.4-mini",
                temperature=1.0,
                stream=True,
                response_metadata={},
            )
            async for _ in stream:
                pass

        assert annotation_prompts == [{}]
        assert mock_start_llm_span.call_args.kwargs["input_data"] == []

    @pytest.mark.asyncio
    async def test_llmobs_annotations_cover_prompt_input_output_and_metrics(self):
        from framework.billing.execution_charges import BillableLineItem, ExecutionCharge

        service = LiteLLMService()
        execution_charge = ExecutionCharge(
            source="rate_card",
            source_reference="rate-card-observability-test",
            lines=(
                BillableLineItem(
                    meter="input_tokens",
                    quantity=Decimal(5),
                    unit="token",
                    unit_size=Decimal(1),
                    unit_price=Decimal("0.025"),
                    amount=Decimal("0.125"),
                ),
                BillableLineItem(
                    meter="output_tokens",
                    quantity=Decimal(7),
                    unit="token",
                    unit_size=Decimal(7),
                    unit_price=Decimal("0.25"),
                    amount=Decimal("0.25"),
                ),
            ),
            total=Decimal("0.375"),
        )
        exact_breakdown = {
            "input_cost_usd": Decimal("0.125"),
            "output_cost_usd": Decimal("0.25"),
            "cached_cost_usd": Decimal(0),
            "cache_write_cost_usd": Decimal(0),
            "total_cost_usd": Decimal("0.375"),
            "pricing_version": "test",
            "pricing_basis": {"model_name": "openai/gpt-5.4-mini", "pricing_version": "test"},
            "execution_charge": execution_charge,
        }

        async def fake_stream():
            yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta="Hello")
            yield SimpleNamespace(
                type="response.output_item.added",
                output_index=0,
                item=SimpleNamespace(
                    type="function_call",
                    call_id="call_weather_1",
                    id="fc_1",
                    name="get_weather",
                    arguments="",
                    model_dump=lambda: {
                        "type": "function_call",
                        "call_id": "call_weather_1",
                        "id": "fc_1",
                        "name": "get_weather",
                        "arguments": "",
                    },
                ),
            )
            yield SimpleNamespace(
                type="response.function_call_arguments.delta",
                output_index=0,
                item_id="fc_1",
                delta='{"city":"Paris"}',
            )
            yield SimpleNamespace(
                type="response.function_call_arguments.done",
                output_index=0,
                item_id="fc_1",
                arguments='{"city":"Paris"}',
            )
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(
                    id="resp_llmobs",
                    output=[
                        SimpleNamespace(
                            type="reasoning",
                            summary=[SimpleNamespace(text="Use the weather tool.")],
                            content=[],
                        )
                    ],
                    usage=SimpleNamespace(input_tokens=5, output_tokens=7, total_tokens=12),
                ),
            )

        fake_span = SimpleNamespace(set_tag=MagicMock(), set_tags=MagicMock(), set_metric=MagicMock())
        fake_llmobs_span = SimpleNamespace(span=fake_span)
        recorded: list[tuple[str, dict | None, dict | None]] = []

        @contextmanager
        def fake_annotation_context(*, prompt=None, tags=None):
            recorded.append(("enter", prompt, tags))
            try:
                yield None
            finally:
                recorded.append(("exit", prompt, tags))

        @contextmanager
        def fake_resp_span(*args, **kwargs):  # noqa: ARG001
            yield SimpleNamespace(set_tag=MagicMock(), set_tags=MagicMock(), set_metric=MagicMock())

        class DummyMetrics:
            def histogram(self, *args, **kwargs):  # noqa: ARG002
                pass

            def increment(self, *args, **kwargs):  # noqa: ARG002
                pass

        meta: dict = {}
        with (
            patch("framework.llm.litellm_service._litellm_any") as mock_litellm,
            patch(
                "framework.llm.litellm_service.annotation_context",
                side_effect=fake_annotation_context,
            ) as mock_annotation_context,
            patch(
                "framework.llm.litellm_service.start_llm_span",
                return_value=fake_llmobs_span,
            ) as mock_start_llmobs_span,
            patch("framework.llm.litellm_service.annotate_llmobs_span") as mock_llmobs_annotate,
            patch("framework.llm.litellm_service.finish_llm_span") as mock_finish_llmobs_span,
            patch(
                "framework.llm.litellm_service._cost_breakdown_for_exact_model",
                return_value=(exact_breakdown, False),
            ),
            patch("framework.llm.litellm_service.record_llm_usage_event", new_callable=AsyncMock),
            patch("framework.observability.tracing.start_span", side_effect=fake_resp_span),
            patch("framework.observability.metrics.MetricsClient.get", return_value=DummyMetrics()),
        ):
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            stream = await service.create_response(
                messages=[
                    {"role": "system", "content": "Be helpful."},
                    {"role": "user", "content": "What is the weather in Paris?"},
                ],
                model="openai/gpt-5.4-mini",
                temperature=0.7,
                stream=True,
                tools=[
                    {
                        "type": "function",
                        "function": {
                            "name": "get_weather",
                            "description": "Get weather for a city",
                            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
                        },
                    }
                ],
                response_metadata=meta,
            )

            chunks = []
            async for chunk in stream:
                chunks.append(chunk)

            assembled_content = ""
            for chunk in chunks:
                if hasattr(chunk, "choices") and chunk.choices:
                    delta_content = getattr(chunk.choices[0].delta, "content", None)
                    if isinstance(delta_content, str):
                        assembled_content += delta_content

            assert assembled_content == "Hello"
            assert chunks[-1].choices[0].finish_reason == "tool_calls"
            assert meta["response_id"] == "resp_llmobs"
            assert meta["reasoning_summary"] == "Use the weather tool."

            mock_annotation_context.assert_called_once()
            prompt = mock_annotation_context.call_args.kwargs["prompt"]
            assert prompt["id"] == "agentflow.litellm_service.create_response"
            assert prompt["version"].startswith("sha256:")
            assert recorded[0][0] == "enter"
            assert recorded[-1][0] == "exit"

            mock_start_llmobs_span.assert_called_once()
            first_annotation = mock_llmobs_annotate.call_args_list[0].kwargs
            assert first_annotation["input_data"] == [
                {"role": "system", "content_redacted": True, "content_chars": 11},
                {"role": "user", "content_redacted": True, "content_chars": 29},
            ]
            final_annotation = mock_llmobs_annotate.call_args_list[-1].kwargs
            assert final_annotation["output_data"] == [
                {
                    "role": "assistant",
                    "content_redacted": True,
                    "content_chars": 5,
                    "tool_calls": [
                        {
                            "name": "get_weather",
                            "arguments_redacted": True,
                            "tool_id": "call_weather_1",
                            "type": "function",
                        }
                    ],
                },
                {
                    "role": "assistant",
                    "content_redacted": True,
                    "content_chars": 21,
                    "metadata": {"content_type": "reasoning"},
                },
            ]
            assert final_annotation["metrics"]["input_tokens"] == 5.0
            assert final_annotation["metrics"]["output_tokens"] == 7.0
            assert final_annotation["metrics"]["total_tokens"] == 12.0
            assert final_annotation["metrics"]["time_to_first_token"] > 0.0
            assert final_annotation["metrics"]["total_cost"] == 0.375
            assert final_annotation["metrics"]["input_cost"] == 0.125
            assert final_annotation["metrics"]["output_cost"] == 0.25
            assert final_annotation["tags"] == {
                "llm.model": "openai/gpt-5.4-mini",
                "llm.stream": "True",
                "llm.operation": "responses_api",
                "llm.reasoning_mode": "omitted",
            }
            mock_finish_llmobs_span.assert_called_once_with(fake_llmobs_span)

    @pytest.mark.asyncio
    async def test_llmobs_span_is_finished_when_aresponses_raises(self):
        service = LiteLLMService(enable_cost_tracking=False)
        requested_model = "openai/gpt-5.4-mini"
        resolved_model = "openai/gpt-5.4"
        arm_dispatch = AsyncMock(return_value=None)

        fake_llmobs_span = SimpleNamespace(
            span=SimpleNamespace(set_tag=MagicMock(), set_tags=MagicMock(), set_metric=MagicMock())
        )
        finished = []

        @contextmanager
        def fake_annotation_context(*, prompt=None, tags=None):  # noqa: ARG001
            yield None

        @contextmanager
        def fake_resp_span(*args, **kwargs):  # noqa: ARG001
            yield SimpleNamespace(set_tag=MagicMock(), set_tags=MagicMock(), set_metric=MagicMock())

        class DummyMetrics:
            def histogram(self, *args, **kwargs):  # noqa: ARG002
                pass

            def increment(self, *args, **kwargs):  # noqa: ARG002
                pass

        with (
            patch("framework.llm.litellm_service._litellm_any") as mock_litellm,
            patch(
                "framework.llm.litellm_service.resolve_tenant_model",
                new=AsyncMock(return_value=SimpleNamespace(model=resolved_model)),
            ),
            patch("framework.llm.litellm_service.arm_provider_dispatch_accounting", new=arm_dispatch),
            patch(
                "framework.llm.litellm_service.annotation_context",
                side_effect=fake_annotation_context,
            ),
            patch(
                "framework.llm.litellm_service.start_llm_span",
                return_value=fake_llmobs_span,
            ),
            patch("framework.llm.litellm_service.annotate_llmobs_span"),
            patch(
                "framework.llm.litellm_service.finish_llm_span",
                side_effect=lambda *args, **kwargs: finished.append((args, kwargs)),
            ),
            patch("framework.observability.tracing.start_span", side_effect=fake_resp_span),
            patch("framework.observability.metrics.MetricsClient.get", return_value=DummyMetrics()),
        ):
            mock_litellm.aresponses = AsyncMock(side_effect=RuntimeError("provider blew up"))
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            with pytest.raises(RuntimeError):
                await service.create_response(
                    messages=[{"role": "user", "content": "Hi"}],
                    model=requested_model,
                    temperature=0.7,
                    stream=True,
                    response_metadata={},
                )

        assert arm_dispatch.await_args.kwargs["requested_model_name"] == requested_model
        assert arm_dispatch.await_args.kwargs["resolved_model_name"] == resolved_model
        assert finished
        assert finished[0][0][0] == fake_llmobs_span

    @pytest.mark.asyncio
    async def test_non_stream_response_span_gets_redacted_provider_exception(self):
        service = LiteLLMService(enable_cost_tracking=False)
        secret = "provider-secret-value"

        class FakeSpanContext:
            def __init__(self):
                self.exit_args = None

            def __enter__(self):
                return SimpleNamespace(set_tag=MagicMock(), set_tags=MagicMock(), set_metric=MagicMock())

            def __exit__(self, *args):
                self.exit_args = args
                return False

        fake_llmobs_span = SimpleNamespace(
            span=SimpleNamespace(set_tag=MagicMock(), set_tags=MagicMock(), set_metric=MagicMock())
        )
        span_context = FakeSpanContext()

        @contextmanager
        def fake_annotation_context(*, prompt=None, tags=None):  # noqa: ARG001
            yield None

        with (
            patch("framework.llm.litellm_service._litellm_any") as mock_litellm,
            patch(
                "framework.llm.litellm_service.admit_llm_request",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
                new=AsyncMock(return_value=_resolved_credentials()),
            ),
            patch(
                "framework.llm.litellm_service.resolve_tenant_model",
                new=AsyncMock(return_value=SimpleNamespace(model="openai/gpt-5.4-mini")),
            ),
            patch("framework.llm.litellm_service.install_shared_http_client"),
            patch(
                "framework.llm.litellm_service.annotation_context",
                side_effect=fake_annotation_context,
            ),
            patch("framework.llm.litellm_service.start_llm_span", return_value=fake_llmobs_span),
            patch("framework.llm.litellm_service.annotate_llmobs_span"),
            patch("framework.llm.litellm_service.finish_llm_span"),
            patch("framework.llm.litellm_service.start_span", return_value=span_context),
            patch("framework.llm.litellm_service.record_llm_usage_event", new=AsyncMock()),
        ):
            mock_litellm.aresponses = AsyncMock(side_effect=RuntimeError(f"provider failed api_key={secret}"))

            with pytest.raises(RuntimeError):
                await service.create_response(
                    messages=[{"role": "user", "content": "Hi"}],
                    model="openai/gpt-5.4-mini",
                    temperature=0.7,
                    stream=False,
                    response_metadata={},
                )

        assert span_context.exit_args is not None
        exc_type, exc_value, _traceback = span_context.exit_args
        assert exc_type is RedactedProviderDiagnosticError
        assert isinstance(exc_value, RedactedProviderDiagnosticError)
        assert secret not in str(exc_value)
        assert "api_key=[REDACTED]" in str(exc_value)


# ---------------------------------------------------------------------------
# Encrypted reasoning capture + replay (OpenAI reasoning.encrypted_content)
# ---------------------------------------------------------------------------


def _reasoning_payload(
    *,
    model: str = "openai/gpt-5.4",
    item_id: str = "rs_1",
    encrypted_content: str = "ENCRYPTED_BLOB",
    next_call_id: str | None = "call_1",
    summary: list | None = None,
) -> dict:
    return {
        "model": model,
        "items": [
            {
                "id": item_id,
                "encrypted_content": encrypted_content,
                "summary": summary or [],
                "next_call_id": next_call_id,
            }
        ],
    }


def _tool_call(call_id: str = "call_1", name: str = "get_weather") -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": "{}"},
    }


def _tool_definition(name: str = "get_weather") -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": "Get weather",
            "parameters": {"type": "object", "properties": {}},
        },
    }


class TestResponsesTerminalMetadata:
    @pytest.mark.parametrize("output", ["", "not-a-list"])
    def test_terminal_metadata_rejects_invalid_output_shape(self, output):
        service = LiteLLMService.__new__(LiteLLMService)

        with pytest.raises(LLMProtocolError, match="output must be a list"):
            service._capture_responses_terminal_metadata(
                SimpleNamespace(id="resp_bad_output", output=output, usage=None),
                {},
                model="openai/gpt-5.4",
            )

    def test_terminal_metadata_counts_applied_compaction_without_persisting_blob(self):
        service = LiteLLMService.__new__(LiteLLMService)
        metadata: dict = {}

        with patch("framework.observability.metrics.safe_increment") as increment:
            service._capture_responses_terminal_metadata(
                SimpleNamespace(
                    id="resp_compacted",
                    output=[
                        SimpleNamespace(
                            type="compaction",
                            id="cmp_1",
                            encrypted_content="ENCRYPTED_COMPACTION",
                            created_by="provider-output-only",
                        )
                    ],
                    usage=None,
                ),
                metadata,
                model="openai/gpt-5.4",
            )

        assert metadata["_responses_terminal"]["compaction_item_count"] == 1
        assert "compaction_items" not in metadata
        increment.assert_called_once_with(
            "context_ledger.events",
            tags=["decision:compaction", "outcome:applied"],
            include_tenant=False,
        )


class TestEncryptedReasoningCapture:
    def test_capture_records_items_with_anchors(self):
        service = LiteLLMService.__new__(LiteLLMService)
        output = [
            SimpleNamespace(
                type="reasoning",
                id="rs_msg",
                encrypted_content="ENC_MSG",
                summary=[SimpleNamespace(text="planning the answer")],
            ),
            SimpleNamespace(type="message", content=[]),
            SimpleNamespace(type="reasoning", id="rs_fc", encrypted_content="ENC_FC", summary=[]),
            SimpleNamespace(type="function_call", call_id="call_9", name="t", arguments="{}"),
        ]
        metadata: dict = {}
        service._capture_responses_terminal_metadata(
            SimpleNamespace(
                id="resp_1",
                output=output,
                usage={"input_tokens": 10, "output_tokens": 30, "output_tokens_details": {"reasoning_tokens": 21}},
            ),
            metadata,
            model="openai/gpt-5.4",
        )
        assert metadata["response_id"] == "resp_1"
        assert metadata["reasoning_items"] == {
            "model": "openai/gpt-5.4",
            "reasoning_tokens": 21,
            "items": [
                {
                    "id": "rs_msg",
                    "encrypted_content": "ENC_MSG",
                    "summary": [{"type": "summary_text", "text": "planning the answer"}],
                    "next_call_id": None,
                },
                {
                    "id": "rs_fc",
                    "encrypted_content": "ENC_FC",
                    "summary": [],
                    "next_call_id": "call_9",
                },
            ],
        }

    def test_capture_skips_items_without_encrypted_content(self):
        # Reasoning items arrive without encrypted_content when ``include``
        # was not honored — nothing replayable, so no payload is emitted.
        service = LiteLLMService.__new__(LiteLLMService)
        output = [
            SimpleNamespace(type="reasoning", id="rs_1", encrypted_content=None, summary=[]),
            SimpleNamespace(type="function_call", call_id="call_9", name="t", arguments="{}"),
        ]
        metadata: dict = {}
        service._capture_responses_terminal_metadata(
            SimpleNamespace(id="resp_1", output=output, usage=None),
            metadata,
            model="openai/gpt-5.4",
        )
        assert "reasoning_items" not in metadata


class TestEncryptedReasoningReplay:
    def test_replays_reasoning_before_anchored_function_call(self):
        result = LiteLLMService._messages_to_responses_input(
            [
                {"role": "user", "content": "check the weather"},
                {
                    "role": "assistant",
                    "content": "Checking...",
                    "reasoning_items": _reasoning_payload(),
                    "tool_calls": [_tool_call("call_1")],
                },
                {"role": "tool", "tool_call_id": "call_1", "content": '{"temp": 72}'},
            ],
            model="openai/gpt-5.4",
        )
        assert result == [
            {"role": "user", "content": "check the weather"},
            {"role": "assistant", "content": "Checking..."},
            {
                "type": "reasoning",
                "id": "rs_1",
                "summary": [],
                "encrypted_content": "ENCRYPTED_BLOB",
            },
            {"type": "function_call", "call_id": "call_1", "name": "get_weather", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "call_1", "output": '{"temp": 72}'},
        ]

    def test_message_anchored_reasoning_precedes_assistant_message(self):
        result = LiteLLMService._messages_to_responses_input(
            [
                {"role": "user", "content": "check"},
                {
                    "role": "assistant",
                    "content": "Looking now",
                    "reasoning_items": _reasoning_payload(next_call_id=None),
                    "tool_calls": [_tool_call("call_1")],
                },
                {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
            ],
            model="openai/gpt-5.4",
        )
        assert [item.get("type") or item.get("role") for item in result] == [
            "user",
            "reasoning",
            "assistant",
            "function_call",
            "function_call_output",
        ]

    def test_not_replayed_for_turns_before_last_user_message(self):
        # Server-side chaining discards prior-turn reasoning between user
        # turns; the full rebuild mirrors that (and bounds blob token cost)
        # by replaying only the in-flight tool loop.
        result = LiteLLMService._messages_to_responses_input(
            [
                {"role": "user", "content": "check"},
                {
                    "role": "assistant",
                    "content": "",
                    "reasoning_items": _reasoning_payload(),
                    "tool_calls": [_tool_call("call_1")],
                },
                {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
                {"role": "user", "content": "next question"},
            ],
            model="openai/gpt-5.4",
        )
        assert all(item.get("type") != "reasoning" for item in result)

    def test_not_replayed_on_model_mismatch(self):
        # Encrypted blobs only decrypt on the model that produced them; a
        # mid-conversation model switch must skip replay rather than 400.
        result = LiteLLMService._messages_to_responses_input(
            [
                {"role": "user", "content": "check"},
                {
                    "role": "assistant",
                    "content": "",
                    "reasoning_items": _reasoning_payload(model="openai/gpt-5.4"),
                    "tool_calls": [_tool_call("call_1")],
                },
                {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
            ],
            model="openai/gpt-5.5",
        )
        assert all(item.get("type") != "reasoning" for item in result)

    def test_dangling_anchor_dropped(self):
        # The anchor function_call no longer exists in the turn — replaying
        # the reasoning item would trip the Responses API "required
        # following item" validation, so it is dropped instead.
        result = LiteLLMService._messages_to_responses_input(
            [
                {"role": "user", "content": "check"},
                {
                    "role": "assistant",
                    "content": "",
                    "reasoning_items": _reasoning_payload(next_call_id="call_gone"),
                    "tool_calls": [_tool_call("call_1")],
                },
                {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
            ],
            model="openai/gpt-5.4",
        )
        assert all(item.get("type") != "reasoning" for item in result)

    @pytest.mark.asyncio
    async def test_full_rebuild_replays_reasoning_and_requests_include(self):
        """Non-chained OpenAI request: include is set and the in-flight tool
        loop's reasoning items are replayed in the converted input."""
        service = LiteLLMService(enable_cost_tracking=False)

        async def fake_stream():
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_new", output=[]),
            )

        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            stream = await service.create_response(
                messages=[
                    {"role": "user", "content": "check the weather"},
                    {
                        "role": "assistant",
                        "content": "",
                        "reasoning_items": _reasoning_payload(),
                        "tool_calls": [_tool_call("call_1")],
                    },
                    {"role": "tool", "tool_call_id": "call_1", "content": '{"temp": 72}'},
                ],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=True,
                tools=[_tool_definition()],
                response_metadata={},
            )
            async for _ in stream:
                pass

            call_kwargs = mock_litellm.aresponses.call_args.kwargs
            assert call_kwargs["include"] == ["reasoning.encrypted_content"]
            assert "previous_response_id" not in call_kwargs
            reasoning_items = [item for item in call_kwargs["input"] if item.get("type") == "reasoning"]
            assert reasoning_items == [
                {
                    "type": "reasoning",
                    "id": "rs_1",
                    "summary": [],
                    "encrypted_content": "ENCRYPTED_BLOB",
                }
            ]
            item_types = [item.get("type") or item.get("role") for item in call_kwargs["input"]]
            assert item_types.index("reasoning") + 1 == item_types.index("function_call")

    @pytest.mark.asyncio
    async def test_chained_request_does_not_replay_reasoning(self):
        """Chained continuation: the server already holds reasoning state, so
        the minimal input carries no reasoning items even when the history
        messages have payloads attached."""
        service = LiteLLMService(enable_cost_tracking=False)

        async def fake_stream():
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_chain", output=[]),
            )

        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"

            stream = await service.create_response(
                messages=[
                    {"role": "user", "content": "check the weather"},
                    {
                        "role": "assistant",
                        "content": "",
                        "reasoning_items": _reasoning_payload(),
                        "tool_calls": [_tool_call("call_1")],
                    },
                    {"role": "tool", "tool_call_id": "call_1", "content": '{"temp": 72}'},
                ],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=True,
                tools=[_tool_definition()],
                response_metadata={"previous_response_id": "resp_prev"},
            )
            async for _ in stream:
                pass

            call_kwargs = mock_litellm.aresponses.call_args.kwargs
            assert call_kwargs["previous_response_id"] == "resp_prev"
            assert call_kwargs["include"] == ["reasoning.encrypted_content"]
            assert call_kwargs["input"] == [
                {"type": "function_call_output", "call_id": "call_1", "output": '{"temp": 72}'},
            ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("model", "reasoning", "include"),
        [
            ("xai/grok-4", None, ["reasoning.encrypted_content"]),
            ("xai/grok-4-1-fast-reasoning", None, ["reasoning.encrypted_content"]),
            ("xai/grok-4-1-fast-non-reasoning", None, None),
            ("openai/gpt-5.4", ReasoningConfig(mode="disabled"), None),
        ],
    )
    async def test_include_follows_the_catalog_reasoning_artifact(self, model, reasoning, include):
        service = LiteLLMService(enable_cost_tracking=False)
        fake_result = SimpleNamespace(
            id="resp_1",
            output=[],
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
        )

        with mocked_non_stream_responses(fake_result, model=model) as mock_litellm:
            await service.create_response(
                messages=[{"role": "user", "content": "hi"}],
                model=model,
                temperature=0.7,
                stream=False,
                reasoning=reasoning,
                response_metadata={},
            )

        assert mock_litellm.aresponses.call_args.kwargs.get("include") == include


# ---------------------------------------------------------------------------
# Unpaired function_call repair on full rebuild
# ---------------------------------------------------------------------------


class TestUnpairedFunctionCallRepair:
    def test_synthesizes_cancelled_output_for_unpaired_call(self):
        result = LiteLLMService._messages_to_responses_input(
            [
                {"role": "user", "content": "check"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [_tool_call("call_orphan")],
                },
            ],
            model="openai/gpt-5.4",
        )
        assert result[1] == {
            "type": "function_call",
            "call_id": "call_orphan",
            "name": "get_weather",
            "arguments": "{}",
        }
        synthesized = result[2]
        assert synthesized["type"] == "function_call_output"
        assert synthesized["call_id"] == "call_orphan"
        output = json.loads(synthesized["output"])
        assert output["status"] == "cancelled"
        assert output["tool_call_id"] == "call_orphan"

    def test_partially_paired_turn_repairs_only_missing_call(self):
        result = LiteLLMService._messages_to_responses_input(
            [
                {"role": "user", "content": "check"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [_tool_call("call_done"), _tool_call("call_missing", name="other_tool")],
                },
                {"role": "tool", "tool_call_id": "call_done", "content": "ok"},
            ],
            model="openai/gpt-5.4",
        )
        outputs_by_call_id = {
            item["call_id"]: item["output"] for item in result if item.get("type") == "function_call_output"
        }
        assert outputs_by_call_id["call_done"] == "ok"
        assert json.loads(outputs_by_call_id["call_missing"])["status"] == "cancelled"
        # The real tool output is untouched and arrives exactly once.
        assert sum(1 for item in result if item.get("type") == "function_call_output") == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "chunks",
    [
        ("[Sys", "tem: Empty message ", "content sanitised to satisfy protocol]"),
        ("[Sys", "tem: Empty message ", "content sanitised to satisfy pretty]"),
        ("[Sys", "tem: Empty message ", "content sani"),
        ("[Sys", "tem: Empty message "),
    ],
    ids=["complete", "altered-suffix", "eof-mid-word", "eof-after-message"],
)
async def test_internal_placeholder_never_reaches_stream_or_durable_text(monkeypatch, chunks):
    """Split internal text is rejected before any assistant text can be saved."""
    from unittest.mock import AsyncMock

    from framework.agents._models import ChatTurnPayload
    from framework.agents.agent import Agent
    from framework.models.executable import Event, ExecutionContext

    service = LiteLLMService(enable_cost_tracking=False)
    agent = Agent(name="PlaceholderBoundary")
    context = ExecutionContext(call_id="call_placeholder", root_call_id="call_placeholder", conversation_id="conv_qa")

    async def provider_stream():
        for text in chunks:
            yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta=text)
        yield SimpleNamespace(type="response.completed", response=SimpleNamespace(id="resp_placeholder", output=[]))

    async def chat(**kwargs):
        text = ""
        async for chunk in service._adapt_responses_stream(provider_stream(), {}, model="anthropic/claude-sonnet-4-6"):
            if chunk.choices[0].delta.content:
                text += chunk.choices[0].delta.content
                yield Event.delta(call_id=context.call_id, content=chunk.choices[0].delta.content), None
        yield (
            None,
            ChatTurnPayload(
                final_response=text,
                tool_calls=[],
                reasoning_summary=None,
                thinking_blocks=None,
                reasoning_items=None,
                finish_reason="stop",
            ),
        )

    monkeypatch.setattr(agent, "chat", chat)
    begin = AsyncMock()
    checkpoint = AsyncMock()
    outbox = AsyncMock()
    monkeypatch.setattr("framework.agents.agent.ExecutionService.begin_assistant_message_state", begin)
    monkeypatch.setattr("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", checkpoint)
    monkeypatch.setattr("framework.agents.agent.enqueue_outbox_and_apply", outbox)
    visible = []
    with pytest.raises(LLMProtocolError, match="internal empty-message placeholder"):
        async for event, _ in agent._process_chat_turn(context):
            if event is not None and isinstance(event.content, str):
                visible.append(event.content)
    assert visible == []
    begin.assert_not_awaited()
    checkpoint.assert_not_awaited()
    outbox.assert_not_awaited()
