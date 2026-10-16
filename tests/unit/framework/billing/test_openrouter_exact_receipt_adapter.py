from __future__ import annotations

from decimal import Decimal
import traceback
from unittest.mock import AsyncMock, MagicMock

import httpx
import litellm
from litellm.llms.openai.chat.gpt_transformation import OpenAIGPTConfig
from litellm.llms.openrouter.chat.transformation import (
    OpenRouterChatCompletionStreamingHandler,
    OpenrouterConfig,
)
from litellm.types.utils import ModelResponse
import pytest

from framework.billing.openrouter_exact_receipt_adapter import (
    OpenRouterExactReceiptStreamError,
    install_openrouter_exact_receipt_adapter,
)
from framework.billing.provider_receipts import (
    PROVIDER_COST_RECEIPT_HIDDEN_KEY,
    InvalidProviderCostReceiptError,
    ProviderCostReceipt,
)

_EXACT_COST = Decimal("0.00012345678901234567890123456789")


def _raw_chat_response(cost_json: str | None) -> httpx.Response:
    usage_cost = "" if cost_json is None else f',"cost":{cost_json}'
    return httpx.Response(
        200,
        content=(
            "{"
            '"id":"generation-exact-cost",'
            '"object":"chat.completion",'
            '"created":1,'
            '"model":"openai/gpt-test",'
            '"choices":[{"index":0,"message":{"role":"assistant","content":"ok"},'
            '"finish_reason":"stop"}],'
            '"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2'
            f"{usage_cost}}}"
            "}"
        ).encode(),
    )


def _transform_openrouter(raw_response: httpx.Response, model_response: ModelResponse | None = None) -> ModelResponse:
    return OpenrouterConfig().transform_response(
        model="openai/gpt-test",
        raw_response=raw_response,
        model_response=model_response or ModelResponse(),
        logging_obj=MagicMock(),
        request_data={},
        messages=[],
        optional_params={},
        litellm_params={},
        encoding=MagicMock(),
    )


def test_real_pinned_nonstream_transform_preserves_exact_openrouter_cost() -> None:
    install_openrouter_exact_receipt_adapter()

    result = _transform_openrouter(_raw_chat_response(str(_EXACT_COST)))

    assert result._hidden_params[PROVIDER_COST_RECEIPT_HIDDEN_KEY] == ProviderCostReceipt(
        total_cost_usd=_EXACT_COST,
        source="chat_response.usage.cost",
        reference="generation-exact-cost",
    )
    assert type(result.usage.cost) is float


def test_real_pinned_streaming_handler_preserves_exact_openrouter_cost() -> None:
    install_openrouter_exact_receipt_adapter()
    sse_line = (
        "data: {"
        '"id":"generation-exact-cost","created":1,"model":"openai/gpt-test",'
        '"choices":[],"usage":{"prompt_tokens":1,"completion_tokens":1,'
        f'"total_tokens":2,"cost":{_EXACT_COST}'
        "}}"
    )
    handler = OpenRouterChatCompletionStreamingHandler(
        streaming_response=iter([sse_line]),
        sync_stream=True,
    )

    chunk = next(handler)

    assert chunk._hidden_params[PROVIDER_COST_RECEIPT_HIDDEN_KEY] == ProviderCostReceipt(
        total_cost_usd=_EXACT_COST,
        source="chat_stream.usage.cost",
        reference="generation-exact-cost",
    )
    assert type(chunk.usage.cost) is float


@pytest.mark.asyncio
@pytest.mark.parametrize("sync_stream", [True, False])
async def test_complete_stream_keeps_the_late_exact_receipt_on_synthesized_usage(sync_stream: bool) -> None:
    """Live eval lost usage.cost after finish_reason because LiteLLM reused an earlier hidden-params snapshot."""
    install_openrouter_exact_receipt_adapter()
    prefix = 'data: {"id":"generation-late-cost","created":1,"model":"openai/gpt-test",'
    lines = [
        prefix + '"choices":[{"index":0,"delta":{"content":"4","role":"assistant"},"finish_reason":null}]}',
        prefix + '"choices":[{"index":0,"delta":{"content":""},"finish_reason":"stop"}]}',
        prefix
        + '"choices":[{"index":0,"delta":{"content":""},"finish_reason":"stop"}],'
        + '"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2,"cost":'
        + str(_EXACT_COST)
        + "}}",
        "data: [DONE]",
    ]

    async def async_lines():
        for line in lines:
            yield line

    handler = OpenRouterChatCompletionStreamingHandler(
        streaming_response=iter(lines) if sync_stream else async_lines(), sync_stream=sync_stream
    )
    logging_obj = MagicMock(async_success_handler=AsyncMock())
    logging_obj.model_call_details = {"litellm_params": {}}
    wrapper = litellm.CustomStreamWrapper(
        completion_stream=handler,
        model="openai/gpt-test",
        custom_llm_provider="openrouter",
        logging_obj=logging_obj,
        stream_options={"include_usage": True},
    )
    chunks = list(wrapper) if sync_stream else [chunk async for chunk in wrapper]
    terminal = chunks[-1]
    assert terminal.usage.total_tokens == 2
    assert terminal._hidden_params[PROVIDER_COST_RECEIPT_HIDDEN_KEY] == ProviderCostReceipt(
        total_cost_usd=_EXACT_COST, source="chat_stream.usage.cost", reference="generation-late-cost"
    )


@pytest.mark.parametrize("cost_json", ['"not-a-number"', "-0.01", "true", "null", "NaN"])
def test_present_malformed_nonstream_cost_fails_closed(cost_json: str) -> None:
    install_openrouter_exact_receipt_adapter()

    with pytest.raises(InvalidProviderCostReceiptError, match="usage.cost"):
        _transform_openrouter(_raw_chat_response(cost_json))


def test_present_malformed_streaming_cost_fails_closed() -> None:
    install_openrouter_exact_receipt_adapter()
    sensitive_content = "sensitive-user-derived-stream-content"
    handler = OpenRouterChatCompletionStreamingHandler(
        streaming_response=iter(
            [
                'data: {"id":"bad","created":1,"model":"openai/gpt-test",'
                f'"choices":[{{"delta":{{"content":"{sensitive_content}"}}}}],'
                '"usage":{"cost":"not-a-number"}}'
            ]
        ),
        sync_stream=True,
    )

    with pytest.raises(OpenRouterExactReceiptStreamError, match="exact cost receipt is invalid") as exc_info:
        next(handler)

    error = str(exc_info.value)
    rendered_traceback = "".join(traceback.format_exception(exc_info.value))
    assert "Received chunk:" not in error
    assert sensitive_content not in error
    assert "not-a-number" not in error
    assert sensitive_content not in rendered_traceback
    assert "not-a-number" not in rendered_traceback


def test_missing_cost_remains_absent() -> None:
    install_openrouter_exact_receipt_adapter()

    result = _transform_openrouter(_raw_chat_response(None))

    assert PROVIDER_COST_RECEIPT_HIDDEN_KEY not in result._hidden_params


def test_conflicting_existing_receipt_fails_closed() -> None:
    install_openrouter_exact_receipt_adapter()
    model_response = ModelResponse()
    model_response._hidden_params[PROVIDER_COST_RECEIPT_HIDDEN_KEY] = ProviderCostReceipt(
        total_cost_usd=Decimal("0.01"),
        source="existing",
    )

    with pytest.raises(InvalidProviderCostReceiptError, match="conflicting"):
        _transform_openrouter(_raw_chat_response(str(_EXACT_COST)), model_response)


def test_install_is_idempotent() -> None:
    install_openrouter_exact_receipt_adapter()
    first_nonstream = OpenrouterConfig.transform_response
    first_stream = OpenRouterChatCompletionStreamingHandler._handle_string_chunk
    first_chunk_creator = litellm.CustomStreamWrapper.chunk_creator

    install_openrouter_exact_receipt_adapter()

    assert OpenrouterConfig.transform_response is first_nonstream
    assert OpenRouterChatCompletionStreamingHandler._handle_string_chunk is first_stream
    assert litellm.CustomStreamWrapper.chunk_creator is first_chunk_creator


def test_install_does_not_modify_direct_openai_transform() -> None:
    direct_transform = OpenAIGPTConfig.transform_response

    install_openrouter_exact_receipt_adapter()

    assert OpenAIGPTConfig.transform_response is direct_transform
    direct_result = OpenAIGPTConfig().transform_response(
        model="gpt-test",
        raw_response=_raw_chat_response(None),
        model_response=ModelResponse(),
        logging_obj=MagicMock(),
        request_data={},
        messages=[],
        optional_params={},
        litellm_params={},
        encoding=MagicMock(),
    )
    assert PROVIDER_COST_RECEIPT_HIDDEN_KEY not in direct_result._hidden_params
