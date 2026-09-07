"""A streamed OpenRouter turn must book the provider's exact cost receipt.

These run the real pinned LiteLLM stream wrapper over OpenRouter's wire format
and the real service stream layering, because the receipt is lost between those
two — not inside either one.
"""

from datetime import datetime
from decimal import Decimal
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import litellm
from litellm.litellm_core_utils.litellm_logging import Logging
from litellm.llms.openrouter.chat.transformation import OpenRouterChatCompletionStreamingHandler
import pytest

from framework.billing.provider_dispatch_attempt import ProviderDispatchAttempt
from framework.llm.litellm_service import LiteLLMService, _prime_async_stream

MODEL = "openrouter/openai/gpt-5.4-nano"
SERVED_MODEL = "openai/gpt-5.4-nano"
EXACT_COST = Decimal("0.00012345678901234567890123456789")

# The live wire format: OpenRouter repeats ``finish_reason`` on a trailing
# chunk and bills there, after the chunk that first reported it.
_SSE_LINES = (
    '{"id":"gen-exact","object":"chat.completion.chunk","created":1,"model":"openai/gpt-5.4-nano",'
    '"provider":"OpenAI","choices":[{"index":0,"delta":{"content":"hi","role":"assistant"},"finish_reason":null}]}',
    '{"id":"gen-exact","object":"chat.completion.chunk","created":1,"model":"openai/gpt-5.4-nano",'
    '"provider":"OpenAI","choices":[{"index":0,"delta":{"content":"","role":"assistant"},"finish_reason":"stop"}]}',
    '{"id":"gen-exact","object":"chat.completion.chunk","created":1,"model":"openai/gpt-5.4-nano",'
    '"provider":"OpenAI","service_tier":"default",'
    '"choices":[{"index":0,"delta":{"content":"","role":"assistant"},"finish_reason":"stop"}],'
    '"usage":{"prompt_tokens":12,"completion_tokens":5,"total_tokens":17,'
    f'"cost":{EXACT_COST}}}}}',
    "[DONE]",
)


def _openrouter_provider_stream() -> litellm.CustomStreamWrapper:
    async def _sse_lines():
        for line in _SSE_LINES:
            yield f"data: {line}"

    logging_obj = Logging(
        model=SERVED_MODEL,
        messages=[{"role": "user", "content": "hi"}],
        stream=True,
        call_type="acompletion",
        start_time=datetime.now(),
        litellm_call_id="openrouter-stream-receipt",
        function_id="openrouter-stream-receipt",
    )
    logging_obj.model_call_details["custom_llm_provider"] = "openrouter"
    return litellm.CustomStreamWrapper(
        completion_stream=OpenRouterChatCompletionStreamingHandler(
            streaming_response=_sse_lines(),
            sync_stream=False,
        ),
        model=SERVED_MODEL,
        custom_llm_provider="openrouter",
        logging_obj=logging_obj,
        stream_options={"include_usage": True},
    )


@pytest.mark.asyncio
async def test_streamed_openrouter_turn_books_the_exact_provider_receipt(caplog):
    """The turn was priced by OpenRouter; accounting must use that price, not a ceiling."""
    service = LiteLLMService()
    accounting = AsyncMock()
    await service._llm_semaphore.acquire()
    slot_stream = service._wrap_stream_with_llm_slot(await _prime_async_stream(_openrouter_provider_stream()))

    with (
        patch.object(service, "_record_stream_usage_accounting", accounting),
        patch.object(service, "_finalize_stream_observability"),
        caplog.at_level(logging.ERROR),
    ):
        wrapped = service._wrap_stream_with_metrics(
            stream_generator=slot_stream,
            messages=[],
            model=MODEL,
            context=None,
            stream=True,
            llmobs_operation="chat_completion",
            provider_dispatch_attempt=ProviderDispatchAttempt(
                outbox_id="outbox-stream-receipt", tenant_id="test", usage_event_key="stream-receipt"
            ),
        )
        async for _chunk in wrapped:
            pass

    receipt = accounting.await_args.kwargs["response_metadata"]["_provider_cost_receipt"]
    assert receipt.total_cost_usd == EXACT_COST
    assert receipt.source == "chat_stream.usage.cost"
    assert receipt.reference == "gen-exact"
    assert accounting.await_args.kwargs["completed"] is True
    # An exhausted stream has no terminal chunk left to drain, and reading one
    # anyway reports the closed LiteLLM wrapper as a provider failure.
    assert "Terminal billing drain failed" not in caplog.text


@pytest.mark.asyncio
async def test_mid_stream_failure_still_reports_a_failed_terminal_drain(caplog):
    """The drain guard must stay silent only for exhaustion, never for a broken stream."""

    class _BreakingStream:
        def __init__(self) -> None:
            self._delivered = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self._delivered:
                raise litellm.exceptions.APIConnectionError(
                    message="OpenrouterException - connection reset",
                    llm_provider="openrouter",
                    model=SERVED_MODEL,
                )
            self._delivered = True
            return SimpleNamespace(
                id="gen-broken",
                model=SERVED_MODEL,
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content="partial", reasoning_content=None, tool_calls=None),
                        finish_reason=None,
                    )
                ],
                usage=None,
            )

    service = LiteLLMService()
    with (
        patch.object(service, "_record_stream_usage_accounting", AsyncMock()),
        patch.object(service, "_finalize_stream_observability"),
        caplog.at_level(logging.ERROR),
        pytest.raises(litellm.exceptions.APIConnectionError),
    ):
        wrapped = service._wrap_stream_with_metrics(
            stream_generator=_BreakingStream(),
            messages=[],
            model=MODEL,
            context=None,
            stream=True,
            llmobs_operation="chat_completion",
            provider_dispatch_attempt=ProviderDispatchAttempt(
                outbox_id="outbox-stream-receipt", tenant_id="test", usage_event_key="stream-receipt"
            ),
        )
        async for _chunk in wrapped:
            pass

    assert "Terminal billing drain failed" in caplog.text
