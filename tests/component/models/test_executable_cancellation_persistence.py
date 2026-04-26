import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from framework.models.enums import ExecutionType
from framework.models.executable import Event, Executable


class _CancellableAgent(Executable):
    @property
    def role(self):
        return ExecutionType.AGENT

    async def _do(self, _input, context, **_kwargs):  # type: ignore[override]
        yield Event.delta(call_id=context.call_id, content="partial")


@pytest.mark.asyncio
async def test_root_agent_cancellation_persists_cancelled_segment():
    exe = _CancellableAgent(name="cancel-test-agent")
    token = asyncio.Event()
    token.set()

    with (
        patch(
            "framework.services.execution_service.ExecutionService.record_agent_text_segment",
            new=AsyncMock(),
        ) as record_agent_text_segment,
        patch(
            "framework.services.execution_service.ExecutionService.log_execution_metrics",
            new=AsyncMock(),
        ),
    ):
        events = []
        async for event in exe.run(
            "hello",
            conversation_id="conv_cancel_1",
            parent_call_id=None,
            cancellation_token=token,
        ):
            events.append(event)

    assert any(e.type == "error" for e in events)
    record_agent_text_segment.assert_awaited_once()
    kwargs = record_agent_text_segment.await_args.kwargs
    assert kwargs["conversation_id"] == "conv_cancel_1"
    assert kwargs["status"] == "cancelled"
    assert kwargs["content"] == ""
