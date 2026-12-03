from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from framework.llm import model_registry
from framework.llm.litellm_service import LiteLLMService
from framework.services.tenant_llm_service import ResolvedLiteLLMCredentials

# Recorded text deltas exercise public/reasoning projection and carry no provider usage receipt.
pytestmark = pytest.mark.usefixtures("stream_pricing_stub")


async def _collect_wrapped_chunks(
    model: str,
    chunks: list[SimpleNamespace],
    *,
    expected_tool_names: set[str] | None = None,
) -> tuple[str, str]:
    async def fake_stream():
        for chunk in chunks:
            yield chunk

    service = LiteLLMService()

    visible_text = ""
    reasoning_text = ""
    with (
        patch("framework.billing.usage_recording.record_llm_usage_event", new=AsyncMock()),
        patch("framework.llm.litellm_service._emit_llm_histograms_async"),
    ):
        async for chunk in service._wrap_stream_with_metrics(
            fake_stream(),
            [],
            model,
            None,
            True,
            tenant_id="tenant_test",
            expected_tool_names=expected_tool_names,
        ):
            if not getattr(chunk, "choices", None):
                continue
            delta = chunk.choices[0].delta
            content = getattr(delta, "content", None)
            reasoning = getattr(delta, "reasoning_content", None)
            if isinstance(content, str):
                visible_text += content
            if isinstance(reasoning, str):
                reasoning_text += reasoning

    return visible_text, reasoning_text


def _chunk(content: str | None = None, *, reasoning_content: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                delta=SimpleNamespace(
                    content=content,
                    reasoning_content=reasoning_content,
                    tool_calls=None,
                ),
                finish_reason=None,
            )
        ],
    )


async def _run_non_stream_completion_message(message: SimpleNamespace):
    model = "bedrock/amazon.nova-pro-v1:0"
    # Core ships adaptive Claude. Exercise a non-thinking tenant model with explicit fixture prices.
    spec = model_registry.ModelSpec(
        name="Non-thinking Bedrock fixture",
        released_at="2024-12-03",
        provider="bedrock",
        context_window=128000,
        max_tokens=8192,
        cost_per_1k_tokens={
            "input": Decimal("0.01"),
            "output": Decimal("0.02"),
            "cached": Decimal("0.001"),
            "cache_write": None,
        },
    )
    calls = []

    async def complete(request):
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "output": {"message": {"role": "assistant", "content": [{"text": message.content}]}},
                "stopReason": "end_turn",
                "usage": {"inputTokens": 10, "outputTokens": 8, "totalTokens": 18},
            },
        )

    service = LiteLLMService()
    async with httpx.AsyncClient(transport=httpx.MockTransport(complete)) as client:
        with (
            patch.dict(model_registry._CANONICAL_REGISTRY, {model: spec}),
            patch("framework.llm.providers.chat.get_shared_http_client", return_value=client),
            patch("framework.llm.providers.litellm_transport.shared_request_client", return_value=None),
            patch(
                "framework.llm.litellm_service.resolve_tenant_model",
                new=AsyncMock(return_value=SimpleNamespace(model=model, policy=SimpleNamespace(mode="platform"))),
            ),
            patch(
                "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
                new=AsyncMock(
                    return_value=ResolvedLiteLLMCredentials(
                        params={"aws_region_name": "us-east-1", "api_key": "fictional-test-bearer"}
                    )
                ),
            ),
            patch(
                "framework.llm.litellm_service.admit_llm_request",
                new=AsyncMock(return_value=SimpleNamespace(has_reservations=False)),
            ),
            patch("framework.billing.usage_recording.record_llm_usage_event", new=AsyncMock()),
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
            result = await service.create_chat_completion(
                messages=[{"role": "user", "content": "What classes can I book?"}],
                model=model,
                temperature=0.7,
                stream=False,
                max_tokens=4096,
                tenant_id="tenant_test",
            )
    assert len(calls) == 1
    assert calls[0].url.path.endswith("/converse")
    return result


@pytest.mark.asyncio
async def test_bedrock_thinking_tags_are_split_from_public_text() -> None:
    with patch("framework.llm.litellm_service.logger.info") as logger_info:
        visible_text, reasoning_text = await _collect_wrapped_chunks(
            "bedrock/us.amazon.nova-pro-v1:0",
            [
                _chunk("<thinking> I need to call the schedule tool. </thinking>\n\n"),
                _chunk("Here are the classes you can book today."),
            ],
        )

    assert visible_text == "Here are the classes you can book today."
    assert reasoning_text == " I need to call the schedule tool. "
    assert "<thinking>" not in visible_text
    assert "</thinking>" not in visible_text
    assert any(call.kwargs.get("event") == "llm.bedrock.thinking_tags_split" for call in logger_info.call_args_list)


@pytest.mark.asyncio
async def test_bedrock_thinking_tags_can_span_chunks() -> None:
    visible_text, reasoning_text = await _collect_wrapped_chunks(
        "bedrock/us.amazon.nova-pro-v1:0",
        [
            _chunk("<think"),
            _chunk("ing>Plan the tool calls"),
            _chunk(" carefully.</thinking>\n\nFinal answer."),
        ],
    )

    assert visible_text == "Final answer."
    assert reasoning_text == "Plan the tool calls carefully."


@pytest.mark.asyncio
async def test_bedrock_thinking_tag_separator_is_stripped_across_chunks() -> None:
    visible_text, reasoning_text = await _collect_wrapped_chunks(
        "bedrock/us.amazon.nova-pro-v1:0",
        [
            _chunk("<thinking>Plan the tool calls</thinking>"),
            _chunk("\n\nFinal answer."),
        ],
    )

    assert visible_text == "Final answer."
    assert reasoning_text == "Plan the tool calls"


@pytest.mark.asyncio
async def test_bedrock_empty_thinking_tags_are_stripped_from_streaming_public_text() -> None:
    visible_text, reasoning_text = await _collect_wrapped_chunks(
        "bedrock/us.amazon.nova-pro-v1:0",
        [_chunk("<thinking></thinking>\n\nFinal answer.")],
    )

    assert visible_text == "Final answer."
    assert reasoning_text == ""


@pytest.mark.asyncio
async def test_bedrock_trailing_pending_public_text_uses_last_chunk_for_protocol_validation() -> None:
    chunk = _chunk("Visible <think")
    validation_events: list[object | None] = []

    def capture_public_text_delta(text: str, **kwargs) -> None:
        if text.endswith("<think"):
            validation_events.append(kwargs.get("event"))

    with patch("framework.llm.litellm_service._assert_public_text_delta", side_effect=capture_public_text_delta):
        visible_text, reasoning_text = await _collect_wrapped_chunks(
            "bedrock/us.amazon.nova-pro-v1:0",
            [chunk],
            expected_tool_names={"resolve_users"},
        )

    assert visible_text == "Visible <think"
    assert reasoning_text == ""
    assert validation_events == [chunk]


@pytest.mark.asyncio
async def test_bedrock_streaming_reasoning_tags_are_annotated_to_llmobs() -> None:
    async def fake_stream():
        yield _chunk("<thinking>Plan the response.</thinking>")
        yield _chunk("Final answer.")

    captured_output: list[list[dict]] = []

    def capture_llmobs_output(*, output_data=None, **_kwargs) -> None:
        if output_data is not None:
            captured_output.append(output_data)

    service = LiteLLMService()

    with (
        patch("framework.billing.usage_recording.record_llm_usage_event", new=AsyncMock()),
        patch("framework.llm.litellm_service._emit_llm_histograms_async"),
        patch("framework.llm.litellm_service.annotate_llmobs_span", side_effect=capture_llmobs_output),
        patch("framework.observability.llmobs.llmobs_capture_content_enabled", return_value=True),
    ):
        async for _ in service._wrap_stream_with_metrics(
            fake_stream(),
            [],
            "bedrock/us.amazon.nova-pro-v1:0",
            None,
            True,
            tenant_id="tenant_test",
            llmobs_span=SimpleNamespace(span=MagicMock(), close=MagicMock()),
            llmobs_input_data=[],
        ):
            pass

    assert captured_output
    reasoning_entries = [
        entry for entry in captured_output[-1] if entry.get("metadata", {}).get("content_type") == "reasoning"
    ]
    assert reasoning_entries == [
        {
            "role": "assistant",
            "metadata": {"content_type": "reasoning"},
            "content": "Plan the response.",
        }
    ]


@pytest.mark.asyncio
async def test_non_bedrock_models_do_not_split_literal_thinking_tags() -> None:
    visible_text, reasoning_text = await _collect_wrapped_chunks(
        "openai/gpt-5.4",
        [_chunk("<thinking>This is literal content.</thinking>")],
    )

    assert visible_text == "<thinking>This is literal content.</thinking>"
    assert reasoning_text == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model",
    ["bedrock/anthropic.claude-sonnet-5-5"],
)
async def test_thinking_capable_bedrock_models_do_not_split_literal_thinking_tags(model: str) -> None:
    visible_text, reasoning_text = await _collect_wrapped_chunks(
        model,
        [_chunk("<thinking>This is literal content.</thinking>")],
    )

    assert visible_text == "<thinking>This is literal content.</thinking>"
    assert reasoning_text == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model",
    ["bedrock/us.amazon.nova-pro-v1:0"],
)
async def test_non_thinking_bedrock_models_split_literal_thinking_tags(model: str) -> None:
    visible_text, reasoning_text = await _collect_wrapped_chunks(
        model,
        [_chunk("<thinking>Plan the reply.</thinking>\n\nFinal answer.")],
    )

    assert visible_text == "Final answer."
    assert reasoning_text == "Plan the reply."


@pytest.mark.asyncio
async def test_bedrock_non_stream_completion_splits_thinking_tags_from_public_text() -> None:
    message = SimpleNamespace(
        content="<thinking>Plan the tool calls.</thinking>\n\nHere are the classes you can book.",
        tool_calls=None,
    )

    with patch("framework.llm.litellm_service.logger.info") as logger_info:
        result = await _run_non_stream_completion_message(message)
    result_message = result.choices[0].message

    assert result_message.content == "Here are the classes you can book."
    assert result_message.reasoning_content == "Plan the tool calls."
    split_logs = [
        call for call in logger_info.call_args_list if call.kwargs.get("event") == "llm.bedrock.thinking_tags_split"
    ]
    assert len(split_logs) == 1
    assert split_logs[0].kwargs["data"] == {
        "model": "bedrock/amazon.nova-pro-v1:0",
        "operation": "chat_completion",
    }


@pytest.mark.asyncio
async def test_bedrock_non_stream_completion_strips_empty_thinking_tags_from_public_text() -> None:
    message = SimpleNamespace(
        content="<thinking></thinking>\n\nHere are the classes you can book.",
        tool_calls=None,
    )

    result = await _run_non_stream_completion_message(message)
    result_message = result.choices[0].message

    assert result_message.content == "Here are the classes you can book."
    assert result_message.reasoning_content is None


@pytest.mark.asyncio
async def test_bedrock_unclosed_thinking_tag_streams_remainder_as_reasoning_and_warns() -> None:
    with patch("framework.llm.litellm_service.logger.warning") as logger_warning:
        visible_text, reasoning_text = await _collect_wrapped_chunks(
            "bedrock/us.amazon.nova-pro-v1:0",
            [
                _chunk("Answer: <thinking>secret plan"),
                _chunk(" continues"),
            ],
        )

    assert visible_text == "Answer: "
    assert reasoning_text == "secret plan continues"
    unclosed_warnings = [
        call
        for call in logger_warning.call_args_list
        if call.kwargs.get("event") == "llm.bedrock.thinking_tag_unclosed"
    ]
    assert len(unclosed_warnings) == 1
    assert unclosed_warnings[0].kwargs["data"] == {
        "model": "bedrock/us.amazon.nova-pro-v1:0",
        "operation": "responses_api",
    }


@pytest.mark.asyncio
async def test_bedrock_closed_thinking_tag_does_not_warn() -> None:
    with patch("framework.llm.litellm_service.logger.warning") as logger_warning:
        await _collect_wrapped_chunks(
            "bedrock/us.amazon.nova-pro-v1:0",
            [_chunk("<thinking>plan</thinking>Final answer.")],
        )

    assert not any(
        call.kwargs.get("event") == "llm.bedrock.thinking_tag_unclosed" for call in logger_warning.call_args_list
    )


@pytest.mark.asyncio
async def test_bedrock_partial_tag_buffering_does_not_emit_empty_chunks() -> None:
    async def fake_stream():
        yield _chunk("Hello ")
        yield _chunk("<think")
        yield _chunk("er gadgets are fun.")

    service = LiteLLMService()

    visible_text = ""
    with (
        patch("framework.billing.usage_recording.record_llm_usage_event", new=AsyncMock()),
        patch("framework.llm.litellm_service._emit_llm_histograms_async"),
    ):
        async for chunk in service._wrap_stream_with_metrics(
            fake_stream(),
            [],
            "bedrock/us.amazon.nova-pro-v1:0",
            None,
            True,
            tenant_id="tenant_test",
        ):
            delta = chunk.choices[0].delta
            content = getattr(delta, "content", None)
            reasoning = getattr(delta, "reasoning_content", None)
            assert content or reasoning, "stream must not emit chunks with neither content nor reasoning"
            if isinstance(content, str):
                visible_text += content

    assert visible_text == "Hello <thinker gadgets are fun."


@pytest.mark.asyncio
async def test_bedrock_non_stream_completion_unclosed_thinking_tag_routes_remainder_to_reasoning() -> None:
    message = SimpleNamespace(
        content="Here are your options.<thinking>never closed reasoning",
        tool_calls=None,
    )

    with patch("framework.llm.litellm_service.logger.warning") as logger_warning:
        result = await _run_non_stream_completion_message(message)
    result_message = result.choices[0].message

    assert result_message.content == "Here are your options."
    assert result_message.reasoning_content == "never closed reasoning"
    assert any(
        call.kwargs.get("event") == "llm.bedrock.thinking_tag_unclosed" for call in logger_warning.call_args_list
    )
