import asyncio

import pytest

from framework.cancellation import OperationCancelled
from framework.llm.litellm_service import LiteLLMService
from framework.models.executable import ExecutionContext


@pytest.mark.asyncio
async def test_wrap_stream_with_metrics_preserves_operation_cancelled():
    service = LiteLLMService()
    token = asyncio.Event()
    token.set()
    context = ExecutionContext(call_id="agent_cancel_test", cancellation_token=token)

    async def stream_generator():
        # One chunk is enough; cancellation is checked per chunk iteration.
        yield object()

    wrapped = service._wrap_stream_with_metrics(
        stream_generator=stream_generator(),
        messages=[],
        model="openai/gpt-5.4",
        context=context,
        stream=True,
    )

    with pytest.raises(OperationCancelled):
        async for _ in wrapped:
            pass
