import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from framework.cancellation import OperationCancelled, cancel_call
from framework.models.enums import ExecutionType
from framework.models.executable import Event, EventMetadata, EventType, Executable
from framework.services.execution_contract import TERMINAL_OUTCOME_BLOCKED, TERMINAL_OUTCOME_USER_STOPPED
from framework.tools.progress import TOOL_PROGRESS_CONTENT_TYPE
from framework.tools.runtime_context import build_tool_runtime_context


class _CancellableAgent(Executable):
    @property
    def role(self):
        return ExecutionType.AGENT

    async def _do(self, _input, context, **_kwargs):  # type: ignore[override]
        yield Event.delta(call_id=context.call_id, content="partial")


class _RootErrorAgent(Executable):
    @property
    def role(self):
        return ExecutionType.AGENT

    async def _do(self, _input, context, **_kwargs):  # type: ignore[override]
        yield Event.error(
            call_id=context.call_id,
            root_call_id=context.root_call_id,
            error_message="root blew up",
            error_type="RuntimeError",
        )


class _NestedLiveAgent(Executable):
    @property
    def role(self):
        return ExecutionType.AGENT

    async def _do(self, _input, context, **_kwargs):  # type: ignore[override]
        yield Event.start(
            call_id="tool_call_1",
            name="progress_tool",
            input={},
            parent_call_id=context.call_id,
            root_call_id=context.root_call_id,
            role=ExecutionType.TOOL,
        )
        yield Event.delta(
            call_id="tool_call_1",
            parent_call_id=context.call_id,
            root_call_id=context.root_call_id,
            content={"type": "tool_progress", "phase": "working", "status": "Working"},
            metadata=EventMetadata(content_type=TOOL_PROGRESS_CONTENT_TYPE, additional_data={"live_output": True}),
        )
        yield Event.delta(call_id=context.call_id, root_call_id=context.root_call_id, content="done")


class _ExternalTerminalOutcomePayloadTool(Executable):
    @property
    def role(self):
        return ExecutionType.TOOL

    async def _do(self, _input, context, **_kwargs):  # type: ignore[override]
        yield Event.delta(
            call_id=context.call_id,
            root_call_id=context.root_call_id,
            content={"terminal_outcome": "external_vendor_value", "ok": True},
            metadata=EventMetadata(content_type="json"),
        )


class _CancelDrainAgent(Executable):
    """Stub agent whose ``_do`` mimics the tool-executor cancellation drain:
    after the token is set it still emits terminal nested END events for
    the in-flight tool calls before the run's ``OperationCancelled`` raise.
    """

    def __init__(self, name, token, closed_flag):
        super().__init__(name=name)
        self._token = token
        self._closed_flag = closed_flag

    @property
    def role(self):
        return ExecutionType.AGENT

    async def _do(self, _input, context, **_kwargs):  # type: ignore[override]
        try:
            # First a normal nested progress delta, then cancellation fires.
            yield Event.delta(
                call_id="tool_call_1",
                parent_call_id=context.call_id,
                root_call_id=context.root_call_id,
                content={"type": "tool_progress", "phase": "working", "status": "Working"},
                metadata=EventMetadata(content_type=TOOL_PROGRESS_CONTENT_TYPE, additional_data={"live_output": True}),
            )
            self._token.set()
            # Post-cancel terminal events for the in-flight tools — these must
            # still reach the consumer so the client spinner stops.
            yield Event.end(
                call_id="tool_call_1",
                parent_call_id=context.call_id,
                root_call_id=context.root_call_id,
                result={
                    "cancelled": True,
                    "terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED,
                },
            )
            yield Event.end(
                call_id="tool_call_2",
                parent_call_id=context.call_id,
                root_call_id=context.root_call_id,
                result={"ok": True},
            )
            # A trailing non-terminal delta that must be suppressed post-cancel.
            yield Event.delta(
                call_id="tool_call_1",
                parent_call_id=context.call_id,
                root_call_id=context.root_call_id,
                content={"type": "tool_progress", "phase": "late", "status": "late"},
                metadata=EventMetadata(content_type=TOOL_PROGRESS_CONTENT_TYPE, additional_data={"live_output": True}),
            )
        finally:
            # Runs when the generator is closed deterministically by ``aclosing``
            # on the cancellation exit path (no GC dependency).
            self._closed_flag["closed"] = True


@pytest.mark.asyncio
async def test_cancellation_forwards_nested_terminal_events_then_closes_do():
    closed_flag = {"closed": False}
    token = asyncio.Event()
    exe = _CancelDrainAgent("cancel-drain-agent", token, closed_flag)

    with (
        patch(
            "framework.services.outbox_service.enqueue_outbox",
            new=AsyncMock(),
        ),
        patch("framework.services.execution_service.ExecutionService.log_execution_metrics", new=AsyncMock()),
    ):
        events = []
        async for event in exe.run(
            "hello",
            call_id="root_call",
            conversation_id="conv_drain_1",
            parent_call_id=None,
            cancellation_token=token,
            stream=True,
        ):
            events.append(event)

    # The in-flight tools' terminal events reached the consumer.
    assert any(
        e.type == EventType.END
        and e.call_id == "tool_call_1"
        and e.content["result"]["terminal_outcome"] == TERMINAL_OUTCOME_USER_STOPPED
        for e in events
    )
    assert any(e.type == EventType.END and e.call_id == "tool_call_2" for e in events)
    # The trailing post-cancel progress delta was suppressed.
    assert not any(
        e.type == EventType.DELTA and isinstance(e.content, dict) and e.content.get("phase") == "late" for e in events
    )
    # The run still terminates with the root cancellation end event.
    assert any(
        e.type == EventType.END
        and e.call_id == "root_call"
        and e.content["result"]["terminal_outcome"] == TERMINAL_OUTCOME_USER_STOPPED
        for e in events
    )
    # ``_do`` was closed deterministically (its ``finally`` ran before ``run``
    # returned) — proving ``aclosing`` closed the generator, not GC.
    assert closed_flag["closed"] is True


@pytest.mark.asyncio
async def test_root_agent_cancellation_persists_cancelled_segment():
    exe = _CancellableAgent(name="cancel-test-agent")
    token = asyncio.Event()
    token.set()

    with (
        patch(
            "framework.services.outbox_service.enqueue_outbox",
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

    assert any(
        e.type == EventType.END and e.content["result"]["terminal_outcome"] == TERMINAL_OUTCOME_USER_STOPPED
        for e in events
    )
    record_agent_text_segment.assert_awaited_once()
    handler, kwargs = record_agent_text_segment.await_args.args
    assert handler == "record_text_segment"
    assert kwargs["part_id"].startswith("seg_terminal_")
    assert kwargs["conversation_id"] == "conv_cancel_1"
    assert kwargs["status"] == "cancelled"
    assert kwargs["content"] == ""


class _HoldUntilCancelledAgent(Executable):
    """Yields once, then waits for cancel_call so the registry still owns the call."""

    def __init__(self, name: str, started: asyncio.Event):
        super().__init__(name=name)
        self._started = started

    @property
    def role(self):
        return ExecutionType.AGENT

    async def _do(self, _input, context, **_kwargs):  # type: ignore[override]
        yield Event.delta(call_id=context.call_id, content="partial")
        self._started.set()
        while context.cancellation_token is None or not context.cancellation_token.is_set():
            await asyncio.sleep(0.01)
        raise OperationCancelled(context.call_id)


@pytest.mark.asyncio
async def test_guardrail_block_cancel_emits_blocked_root_end_not_user_stopped():
    """Regression: guardrail cancel must not be labeled user_stopped on the root END.

    CORE-100 scored empty prompt-guardrail stops as incomplete/missing_tools because
    cancel always became terminal_outcome=user_stopped, so eval treated them as agent
    failures instead of harness blocks.
    """
    call_id = "root_guardrail_blocked"
    started = asyncio.Event()
    exe = _HoldUntilCancelledAgent("blocked-cancel-agent", started)

    with (
        patch(
            "framework.services.outbox_service.enqueue_outbox",
            new=AsyncMock(),
        ),
        patch("framework.services.execution_service.ExecutionService.log_execution_metrics", new=AsyncMock()),
    ):

        async def _collect():
            return [
                event
                async for event in exe.run(
                    "hello",
                    call_id=call_id,
                    conversation_id="conv_blocked_1",
                    parent_call_id=None,
                    stream=True,
                )
            ]

        collect_task = asyncio.create_task(_collect())
        await asyncio.wait_for(started.wait(), timeout=2.0)
        assert await cancel_call(call_id, terminal_outcome=TERMINAL_OUTCOME_BLOCKED) is True
        events = await asyncio.wait_for(collect_task, timeout=2.0)

    root_ends = [e for e in events if e.type == EventType.END and e.call_id == call_id]
    assert len(root_ends) == 1
    assert root_ends[0].content["result"]["terminal_outcome"] == TERMINAL_OUTCOME_BLOCKED
    assert root_ends[0].content["result"]["terminal_outcome"] != TERMINAL_OUTCOME_USER_STOPPED


@pytest.mark.asyncio
async def test_root_error_event_emits_no_success_end():
    exe = _RootErrorAgent(name="root-error-agent")

    with patch("framework.services.execution_service.ExecutionService.log_execution_metrics", new=AsyncMock()):
        events = [event async for event in exe.run("hello", call_id="root_call", stream=True)]

    assert any(event.type == EventType.ERROR and event.call_id == "root_call" for event in events)
    assert not any(event.type == EventType.END and event.call_id == "root_call" for event in events)


@pytest.mark.asyncio
async def test_non_verbose_root_run_streams_nested_live_output_only():
    exe = _NestedLiveAgent(name="nested-live-agent")

    with patch("framework.services.execution_service.ExecutionService.log_execution_metrics", new=AsyncMock()):
        events = [event async for event in exe.run("hello", call_id="root_call", stream=True, verbose=False)]

    assert not any(event.type == EventType.START and event.call_id == "tool_call_1" for event in events)
    progress = [
        event
        for event in events
        if event.type == EventType.DELTA and event.call_id == "tool_call_1" and event.content["phase"] == "working"
    ]
    assert len(progress) == 1


@pytest.mark.asyncio
async def test_tool_result_terminal_outcome_key_is_payload_not_framework_metadata():
    tool = _ExternalTerminalOutcomePayloadTool(name="external_payload_tool")

    with patch("framework.services.execution_service.ExecutionService.log_execution_metrics", new=AsyncMock()):
        events = [
            event
            async for event in tool.run(
                runtime=build_tool_runtime_context(call_id="external_payload_tool_call"),
                input="go",
                stream=False,
                verbose=False,
                call_id="external_payload_tool_call",
            )
        ]

    assert [event.type for event in events] == [EventType.START, EventType.END]
    assert events[-1].content["result"] == {"terminal_outcome": "external_vendor_value", "ok": True}
    assert "terminal_outcome" not in events[-1].metadata.additional_data


@pytest.mark.asyncio
async def test_raised_root_error_commits_terminal_intent_before_error_event():
    class BrokenAgent(_CancellableAgent):
        async def _do(self, _input, context, **_kwargs):
            raise ValueError("broken root")
            yield

    enqueue = AsyncMock()
    with (
        patch("framework.services.outbox_service.enqueue_outbox", enqueue),
        patch("framework.services.execution_service.ExecutionService.log_execution_metrics", new=AsyncMock()),
    ):
        events = [
            event
            async for event in BrokenAgent(name="broken-agent").run(
                "hello", call_id="broken-root", conversation_id="broken-conversation", stream=True
            )
        ]
    handler, payload = enqueue.await_args.args
    assert handler == "record_text_segment"
    assert payload["status"] == "failed"
    assert payload["extra_metadata"]["error_type"] == "ValueError"
    assert payload["extra_metadata"]["error_message"] == events[-1].content["error_message"]
    assert payload["part_id"].startswith("seg_terminal_")
    assert [event.type for event in events][-1] == EventType.ERROR


@pytest.mark.asyncio
async def test_terminal_marker_enqueue_failure_is_not_silently_acknowledged():
    token = asyncio.Event()
    token.set()
    events = []
    with (
        patch(
            "framework.services.outbox_service.enqueue_outbox",
            new=AsyncMock(side_effect=RuntimeError("durable marker unavailable")),
        ),
        patch("framework.services.execution_service.ExecutionService.log_execution_metrics", new=AsyncMock()),
        pytest.raises(RuntimeError, match="durable marker unavailable"),
    ):
        async for event in _CancellableAgent(name="failed-marker").run(
            "hello", call_id="failed-marker", conversation_id="marker-conversation", cancellation_token=token
        ):
            events.append(event)
    assert not any(event.type == EventType.END for event in events)
