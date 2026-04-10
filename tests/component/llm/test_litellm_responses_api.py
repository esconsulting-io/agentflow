"""
Tests for LiteLLMService.create_response() -- single aresponses() path for all providers,
stream adapter, and reasoning capture.
"""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from framework.llm.litellm_service import InvalidPreviousResponseIdError, LiteLLMService


class FakePreviousResponseNotFoundError(Exception):
    pass


# ---------------------------------------------------------------------------
# previous_response_id support detection
# ---------------------------------------------------------------------------


class TestPreviousResponseIdSupport:
    def test_openai_supports(self):
        assert LiteLLMService._supports_previous_response_id("openai/gpt-5.2") is True

    def test_xai_supports(self):
        assert LiteLLMService._supports_previous_response_id("xai/grok-4") is True

    def test_anthropic_does_not_support(self):
        assert LiteLLMService._supports_previous_response_id("anthropic/claude-sonnet-4-20250514") is False

    def test_gemini_does_not_support(self):
        assert LiteLLMService._supports_previous_response_id("gemini/gemini-2.5-flash") is False

    def test_bare_model_defaults_to_openai(self):
        assert LiteLLMService._supports_previous_response_id("gpt-5.2") is True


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

    def test_openai_gpt5_normalizes_legacy_text_parts(self):
        result = LiteLLMService._messages_to_responses_input(
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "please inspect attachment"},
                    ],
                }
            ],
            model="openai/gpt-5",
        )
        assert result == [{"role": "user", "content": [{"type": "input_text", "text": "please inspect attachment"}]}]

    def test_non_openai_models_keep_legacy_text_parts(self):
        result = LiteLLMService._messages_to_responses_input(
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "please inspect attachment"},
                    ],
                }
            ],
            model="anthropic/claude-sonnet-4-20250514",
        )
        assert result == [{"role": "user", "content": [{"type": "text", "text": "please inspect attachment"}]}]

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

    def test_enum_role_converted(self):
        class FakeRole:
            value = "user"

        result = LiteLLMService._messages_to_responses_input([{"role": FakeRole(), "content": "test"}])
        assert result == [{"role": "user", "content": "test"}]

    def test_anthropic_reasoning_content_preserved_in_assistant_input(self):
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
                }
            ],
            model="anthropic/claude-sonnet-4-20250514",
        )
        assert result == [
            {
                "role": "assistant",
                "content": ("<thinking>Need to inspect Salesforce before querying.</thinking>"),
            },
            {
                "type": "function_call",
                "call_id": "call_salesforce_1",
                "name": "query_salesforce",
                "arguments": '{"soql":"SELECT Id FROM Account LIMIT 1"}',
            },
        ]


# ---------------------------------------------------------------------------
# Tool format conversion (chat-completions -> Responses API)
# ---------------------------------------------------------------------------


class TestToolsToResponsesFormat:
    def test_converts_chat_completions_format(self):
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "Get weather",
                    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
                },
            },
        ]
        result = LiteLLMService._tools_to_responses_format(tools)
        assert result == [
            {
                "type": "function",
                "name": "get_weather",
                "description": "Get weather",
                "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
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
            yield SimpleNamespace(type="response.output_text.delta", delta="Hello ")
            yield SimpleNamespace(type="response.output_text.delta", delta="world")
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(
                    id="resp_123",
                    output=[],
                    usage=SimpleNamespace(input_tokens=5, output_tokens=2, total_tokens=7),
                ),
            )

        service = LiteLLMService()
        meta: dict = {}
        chunks = []
        async for chunk in service._adapt_responses_stream(fake_stream(), meta):
            chunks.append(chunk)

        assert len(chunks) == 2
        assert chunks[0].choices[0].delta.content == "Hello "
        assert chunks[1].choices[0].delta.content == "world"
        assert meta["response_id"] == "resp_123"

    @pytest.mark.asyncio
    async def test_text_part_boundary_inserts_paragraph_break(self):
        """Distinct content parts are separated by paragraph breaks, not concatenated raw."""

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

        service = LiteLLMService()
        meta: dict = {}
        chunks = []
        async for chunk in service._adapt_responses_stream(fake_stream(), meta):
            chunks.append(chunk)

        assembled = "".join(c.choices[0].delta.content for c in chunks)
        assert assembled == ("One shot.\n\nI’m checking the remaining two runs now.\n\nQuick update: Nvidia is done.")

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

        service = LiteLLMService()
        meta: dict = {}
        chunks = []
        async for chunk in service._adapt_responses_stream(fake_stream(), meta):
            chunks.append(chunk)

        assembled = "".join(c.choices[0].delta.content for c in chunks)
        assert assembled == "Hello world."

    @pytest.mark.asyncio
    async def test_text_part_boundary_preserves_markdown_and_cjk(self):
        """Paragraph break is safe for markdown formatting and CJK text."""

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

        service = LiteLLMService()
        meta: dict = {}
        chunks = []
        async for chunk in service._adapt_responses_stream(fake_stream(), meta):
            chunks.append(chunk)

        assembled = "".join(c.choices[0].delta.content for c in chunks)
        assert assembled == "**Bold text.**\n\n日本語のテスト"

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

        service = LiteLLMService()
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

        service = LiteLLMService()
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
            yield SimpleNamespace(type="response.output_text.delta", delta="Four")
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

        service = LiteLLMService()
        meta: dict = {}
        async for _ in service._adapt_responses_stream(fake_stream(), meta):
            pass

        assert meta["reasoning_summary"] == "This is simple arithmetic."

    @pytest.mark.asyncio
    async def test_reasoning_summary_from_bridge_format(self):
        """LiteLLM bridge surfaces reasoning as content[].text (not summary)."""

        async def fake_stream():
            yield SimpleNamespace(type="response.output_text.delta", delta="Four")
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

        service = LiteLLMService()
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
                delta="Answer",
            )
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_reason", output=[]),
            )

        service = LiteLLMService()
        meta: dict = {}
        chunks = []
        async for chunk in service._adapt_responses_stream(fake_stream(), meta):
            chunks.append(chunk)

        assert chunks[0].choices[0].delta.reasoning_content == "Think"
        assert chunks[1].choices[0].delta.reasoning_content == "ing..."
        assert chunks[2].choices[0].delta.content == "Answer"


# ---------------------------------------------------------------------------
# create_response() -- all providers go through aresponses()
# ---------------------------------------------------------------------------


class TestCreateResponse:
    @pytest.mark.asyncio
    async def test_anthropic_calls_aresponses(self):
        """Anthropic models now go through aresponses() (LiteLLM bridges internally)."""
        service = LiteLLMService()

        async def fake_stream():
            yield SimpleNamespace(type="response.output_text.delta", delta="hello")
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_anthro", output=[]),
            )

        meta: dict = {}
        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"
            mock_litellm.modify_params = True

            stream = await service.create_response(
                messages=[{"role": "user", "content": "hi"}],
                model="anthropic/claude-sonnet-4-20250514",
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

            mock_litellm.aresponses.assert_called_once()
            call_kwargs = mock_litellm.aresponses.call_args[1]
            assert call_kwargs["model"] == "anthropic/claude-sonnet-4-20250514"
            assert call_kwargs["max_output_tokens"] == 200
            assert call_kwargs["top_p"] == 0.8
            assert call_kwargs["frequency_penalty"] == 0.1
            assert call_kwargs["presence_penalty"] == 0.2
            assert call_kwargs["stop"] == ["STOP"]
            assert call_kwargs["seed"] == 123
            assert content == "hello"

    @pytest.mark.asyncio
    async def test_anthropic_bridge_request_keeps_assistant_reasoning_history(self):
        service = LiteLLMService()

        async def fake_stream():
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_reasoning_history", output=[]),
            )

        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"
            mock_litellm.modify_params = True

            stream = await service.create_response(
                messages=[
                    {
                        "role": "assistant",
                        "content": "",
                        "reasoning_content": "I should inspect Salesforce before querying.",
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
                model="anthropic/claude-sonnet-4-20250514",
                temperature=0.7,
                stream=True,
                response_metadata={},
            )
            async for _ in stream:
                pass

            call_kwargs = mock_litellm.aresponses.call_args[1]
            assert call_kwargs["input"] == [
                {
                    "role": "assistant",
                    "content": ("<thinking>I should inspect Salesforce before querying.</thinking>"),
                },
                {
                    "type": "function_call",
                    "call_id": "call_salesforce_1",
                    "name": "query_salesforce",
                    "arguments": '{"soql":"SELECT Id FROM Account LIMIT 1"}',
                },
            ]

    @pytest.mark.asyncio
    async def test_openai_calls_aresponses(self):
        """OpenAI models also call aresponses()."""
        service = LiteLLMService()

        async def fake_stream():
            yield SimpleNamespace(type="response.output_text.delta", delta="ok")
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
            mock_litellm.modify_params = True

            stream = await service.create_response(
                messages=[{"role": "user", "content": "hi"}],
                model="openai/gpt-5.2",
                temperature=0.7,
                stream=True,
                response_metadata=meta,
            )
            chunks = []
            async for chunk in stream:
                chunks.append(chunk)

            mock_litellm.aresponses.assert_called_once()
            assert any(
                getattr(c.choices[0].delta, "content", None) == "ok"
                for c in chunks
                if hasattr(c, "choices") and c.choices
            )

    @pytest.mark.asyncio
    async def test_previous_response_id_with_user_follow_up_sends_latest_user(self):
        """User follow-up with previous_response_id sends only the latest user content."""
        service = LiteLLMService()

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
            mock_litellm.modify_params = True

            stream = await service.create_response(
                messages=[
                    {"role": "system", "content": "Be helpful"},
                    {"role": "user", "content": "first question"},
                    {"role": "assistant", "content": "first answer"},
                    {"role": "user", "content": "follow-up"},
                ],
                model="openai/gpt-5.2",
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
                    "type": "message",
                    "role": "user",
                    "content": "follow-up",
                }
            ]

    @pytest.mark.asyncio
    async def test_previous_response_id_ignored_for_non_native_provider(self):
        """Anthropic ignores previous_response_id; full history is sent instead."""
        service = LiteLLMService()

        async def fake_stream():
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(id="resp_anthro", output=[]),
            )

        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"
            mock_litellm.modify_params = True

            stream = await service.create_response(
                messages=[
                    {"role": "user", "content": "first question"},
                    {"role": "assistant", "content": "first answer"},
                    {"role": "user", "content": "follow-up"},
                ],
                model="anthropic/claude-sonnet-4-20250514",
                temperature=0.7,
                stream=True,
                response_metadata={"previous_response_id": "resp_prev"},
            )
            async for _ in stream:
                pass

            call_kwargs = mock_litellm.aresponses.call_args[1]
            assert "previous_response_id" not in call_kwargs
            assert isinstance(call_kwargs["input"], list)
            assert len(call_kwargs["input"]) == 3

    @pytest.mark.asyncio
    async def test_previous_response_id_with_tool_results_sends_function_call_outputs(self):
        """Tool-continuation turns send trailing tool outputs as function_call_output items."""
        service = LiteLLMService()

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
            mock_litellm.modify_params = True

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
                model="openai/gpt-5.2",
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
                    "type": "function_call_output",
                    "call_id": "call_weather_1",
                    "output": '{"city":"Paris","temp_f":72}',
                }
            ]

    @pytest.mark.asyncio
    async def test_previous_response_id_normalizes_legacy_user_content_parts_for_openai(self):
        """Continuation input for OpenAI gpt-5 normalizes legacy text parts."""
        service = LiteLLMService()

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
            mock_litellm.modify_params = True

            stream = await service.create_response(
                messages=[
                    {"role": "assistant", "content": "first answer"},
                    {
                        "role": "user",
                        "content": [{"type": "text", "text": "follow-up with legacy part"}],
                    },
                ],
                model="openai/gpt-5.2",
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
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "follow-up with legacy part"}],
                }
            ]

    @pytest.mark.asyncio
    async def test_previous_response_id_not_found_raises_specific_error(self):
        """Missing chained response ids surface as invalid continuation pointers."""
        service = LiteLLMService()

        with patch("framework.llm.litellm_service._litellm_any") as mock_litellm:
            mock_litellm.aresponses = AsyncMock(
                side_effect=FakePreviousResponseNotFoundError("Response with id=resp_prev not found")
            )
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"
            mock_litellm.modify_params = True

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

    @pytest.mark.asyncio
    async def test_tools_converted_to_responses_api_format(self):
        """Tools in chat-completions format are flattened to Responses API format before calling aresponses()."""
        service = LiteLLMService()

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
            mock_litellm.modify_params = True

            stream = await service.create_response(
                messages=[{"role": "user", "content": "What is the weather in Paris?"}],
                model="openai/gpt-5.2",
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
        service = LiteLLMService()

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
            mock_litellm.modify_params = True

            stream = await service.create_response(
                messages=[{"role": "user", "content": "Hi"}],
                model="openai/gpt-5.2",
                temperature=0.7,
                stream=True,
            )
            async for _ in stream:
                pass

            call_kwargs = mock_litellm.aresponses.call_args[1]
            assert "tools" not in call_kwargs
            assert "tool_choice" not in call_kwargs

    @pytest.mark.asyncio
    async def test_reasoning_params_passed_in_both_formats(self):
        """OpenAI Responses calls carry both reasoning and reasoning_effort."""
        service = LiteLLMService()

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
            mock_litellm.modify_params = True

            stream = await service.create_response(
                messages=[{"role": "user", "content": "think about this"}],
                model="openai/gpt-5.2",
                temperature=0.7,
                stream=True,
                reasoning_effort="low",
            )
            async for _ in stream:
                pass

            call_kwargs = mock_litellm.aresponses.call_args[1]
            assert "reasoning" in call_kwargs
            assert "reasoning_effort" in call_kwargs

    @pytest.mark.asyncio
    async def test_reasoning_effort_none_is_sent(self):
        """'none' is a valid Responses API value (GPT-5.2 default) and must be sent."""
        service = LiteLLMService()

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
            mock_litellm.modify_params = True

            with patch("framework.llm.litellm_service.map_reasoning_effort_for_model", return_value="none"):
                stream = await service.create_response(
                    messages=[{"role": "user", "content": "Hi"}],
                    model="openai/gpt-5.2",
                    temperature=0.7,
                    stream=True,
                    reasoning_effort="none",
                )
                async for _ in stream:
                    pass

            call_kwargs = mock_litellm.aresponses.call_args[1]
            assert call_kwargs["reasoning"] == {"effort": "none", "summary": "auto"}
            assert call_kwargs["reasoning_effort"] == "none"

    @pytest.mark.asyncio
    async def test_no_reasoning_effort_omits_reasoning_params(self):
        """When reasoning_effort is not passed, no reasoning params are sent.

        Each model has its own default (GPT-5.2 defaults to 'none', GPT-5 to 'medium').
        We let models use their built-in defaults rather than overriding them.
        """
        service = LiteLLMService()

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
            mock_litellm.modify_params = True

            stream = await service.create_response(
                messages=[{"role": "user", "content": "Hi"}],
                model="openai/gpt-5.2",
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
        service = LiteLLMService()

        async def fake_stream():
            yield SimpleNamespace(type="response.output_text.delta", delta="Hello!")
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
            mock_litellm.modify_params = True

            stream = await service.create_response(
                messages=[{"role": "user", "content": "Hi"}],
                model="openai/gpt-5.2",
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
    async def test_llmobs_annotations_cover_prompt_input_output_and_metrics(self):
        service = LiteLLMService()

        async def fake_stream():
            yield SimpleNamespace(type="response.output_text.delta", delta="Hello")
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

        fake_span = SimpleNamespace(set_tag=MagicMock(), set_metric=MagicMock())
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
            yield SimpleNamespace(set_tag=MagicMock(), set_metric=MagicMock())

        class DummyMetrics:
            def histogram(self, *args, **kwargs):  # noqa: ARG002
                pass

            def increment(self, *args, **kwargs):  # noqa: ARG002
                pass

        meta: dict = {}
        with (
            patch("framework.llm.litellm_service._litellm_any") as mock_litellm,
            patch(
                "framework.llm.litellm_service._llmobs_annotation_context",
                side_effect=fake_annotation_context,
            ) as mock_annotation_context,
            patch(
                "framework.llm.litellm_service._start_llmobs_span",
                return_value=fake_llmobs_span,
            ) as mock_start_llmobs_span,
            patch("framework.llm.litellm_service._llmobs_annotate") as mock_llmobs_annotate,
            patch("framework.llm.litellm_service._finish_llmobs_span") as mock_finish_llmobs_span,
            patch("framework.llm.litellm_service._litellm_cost_breakdown", return_value=(0.125, 0.25)),
            patch("framework.observability.tracing.start_span", side_effect=fake_resp_span),
            patch("framework.observability.metrics.MetricsClient.get", return_value=DummyMetrics()),
        ):
            mock_litellm.aresponses = AsyncMock(return_value=fake_stream())
            mock_litellm.num_retries = 3
            mock_litellm.request_timeout = 60
            mock_litellm.max_budget = 100
            mock_litellm.budget_duration = "30d"
            mock_litellm.modify_params = True

            stream = await service.create_response(
                messages=[
                    {"role": "system", "content": "Be helpful."},
                    {"role": "user", "content": "What is the weather in Paris?"},
                ],
                model="openai/gpt-5.2",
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
                {"role": "system", "content": "Be helpful."},
                {"role": "user", "content": "What is the weather in Paris?"},
            ]
            final_annotation = mock_llmobs_annotate.call_args_list[-1].kwargs
            assert final_annotation["output_data"] == [
                {
                    "role": "assistant",
                    "content": "Hello",
                    "tool_calls": [
                        {
                            "name": "get_weather",
                            "arguments": '{"city":"Paris"}',
                            "tool_id": "call_weather_1",
                            "type": "function",
                        }
                    ],
                },
                {
                    "role": "assistant",
                    "content": "Use the weather tool.",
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
                "llm.model": "openai/gpt-5.2",
                "llm.stream": "True",
                "llm.operation": "responses_api",
            }
            mock_finish_llmobs_span.assert_called_once_with(fake_llmobs_span)

    @pytest.mark.asyncio
    async def test_llmobs_span_is_finished_when_aresponses_raises(self):
        service = LiteLLMService()

        fake_llmobs_span = SimpleNamespace(span=SimpleNamespace(set_tag=MagicMock(), set_metric=MagicMock()))
        finished = []

        @contextmanager
        def fake_annotation_context(*, prompt=None, tags=None):  # noqa: ARG001
            yield None

        @contextmanager
        def fake_resp_span(*args, **kwargs):  # noqa: ARG001
            yield SimpleNamespace(set_tag=MagicMock(), set_metric=MagicMock())

        class DummyMetrics:
            def histogram(self, *args, **kwargs):  # noqa: ARG002
                pass

            def increment(self, *args, **kwargs):  # noqa: ARG002
                pass

        with (
            patch("framework.llm.litellm_service._litellm_any") as mock_litellm,
            patch(
                "framework.llm.litellm_service._llmobs_annotation_context",
                side_effect=fake_annotation_context,
            ),
            patch(
                "framework.llm.litellm_service._start_llmobs_span",
                return_value=fake_llmobs_span,
            ),
            patch("framework.llm.litellm_service._llmobs_annotate"),
            patch(
                "framework.llm.litellm_service._finish_llmobs_span",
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
            mock_litellm.modify_params = True

            with pytest.raises(RuntimeError):
                await service.create_response(
                    messages=[{"role": "user", "content": "Hi"}],
                    model="openai/gpt-5.2",
                    temperature=0.7,
                    stream=True,
                    response_metadata={},
                )

        assert finished
        assert finished[0][0][0] == fake_llmobs_span
