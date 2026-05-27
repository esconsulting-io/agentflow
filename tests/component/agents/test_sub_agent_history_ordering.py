"""
Regression tests for sub-agent scoped history ordering.

The delegated query (user part) is written by the parent ExecutionContext
and the sub-agent's text response (agent part) is written by the sub-agent's
own context. Both must use globally monotonic seq values so that
get_sub_agent_history_parts() returns them in the correct chronological
order: user first, then assistant.

The fix: all sub_agent.run() call sites pass initial_seq=context.seq_counter
so the sub-agent's context continues from the parent's counter.
"""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from framework.agents.agent import Agent
from framework.agents.history_rebuilder import (
    build_sub_agent_scoped_history,
    build_sub_agent_scoped_history_with_seq_map,
)
from framework.agents.sub_agent import SubAgent
from framework.agents.tool_executor import ToolExecutor
from framework.batch.processor import process_sub_agent_job
from framework.context.tool_context import clear_context, set_full_context
from framework.database.base import ConversationPartData
from framework.execution.runtime_context import RuntimeContext
from framework.models.executable import Event, EventType, ExecutionContext
from framework.services import ServiceRegistry
from framework.utils.datetime_utils import utc_now_naive
from framework.utils.kwargs_utils import build_call_id

pytestmark = [
    pytest.mark.core,
    pytest.mark.sub_agents,
]

CONV_ID = "conv_ordering_test"


def _make_part(
    part_type: str,
    content: str | None,
    seq: int,
    parent_call_id: str | None = None,
    call_id: str | None = None,
    **kwargs,
) -> ConversationPartData:
    return ConversationPartData(
        id=f"p_{seq}_{part_type}",
        conversation_id=CONV_ID,
        part_type=part_type,
        seq=seq,
        content=content,
        parent_call_id=parent_call_id,
        call_id=call_id,
        started_at=utc_now_naive(),
        **kwargs,
    )


class TestScopedHistoryOrdering:
    """Verify build_sub_agent_scoped_history produces correct user→assistant order.

    The rebuild produces proper LLM chat-history shape: each iteration's
    ``agent_text`` becomes an assistant message; each ``agent_text`` followed
    by ``tool_request`` rows attaches those tool calls to that assistant
    message; ``tool_response`` rows become ``tool`` messages keyed by
    ``tool_call_id``. The final iteration's assistant has no tool_calls.
    """

    def test_user_before_assistant_single_invocation(self):
        """With the fix, sub-agent text has higher seq than the delegated query."""
        parts = [
            _make_part("user", "What is the status?", seq=101, parent_call_id="inv1"),
            _make_part("agent_text", "Here is the status.", seq=105, parent_call_id="inv1", call_id="inv1"),
        ]
        history = build_sub_agent_scoped_history(parts)
        assert len(history) == 2
        assert history[0]["role"] == "user"
        assert history[1]["role"] == "assistant"
        # Final iteration has no tool_calls.
        assert "tool_calls" not in history[1]

    def test_user_before_assistant_two_invocations(self):
        """Across two invocations, the order is user→assistant→user."""
        parts = [
            _make_part("user", "First question", seq=101, parent_call_id="inv1"),
            _make_part("agent_text", "First answer", seq=105, parent_call_id="inv1", call_id="inv1"),
            _make_part("user", "Follow-up question", seq=201, parent_call_id="inv2"),
        ]
        history = build_sub_agent_scoped_history(parts)
        assert len(history) == 3
        assert history[0] == {"role": "user", "content": "First question"}
        assert history[1] == {"role": "assistant", "content": "First answer"}
        assert history[2] == {"role": "user", "content": "Follow-up question"}

    def test_separate_iterations_produce_separate_assistant_messages(self):
        """Each agent_text row starts a new assistant message — not concatenation.

        The old behavior merged consecutive agent_text rows. The new shape
        treats each agent_text as a fresh iteration of the run loop.
        """
        parts = [
            _make_part("user", "Create a task", seq=101, parent_call_id="inv1"),
            _make_part("agent_text", "I'll create that.", seq=105, parent_call_id="inv1", call_id="inv1"),
            _make_part("agent_text", "Task created successfully.", seq=110, parent_call_id="inv1", call_id="inv1"),
        ]
        history = build_sub_agent_scoped_history(parts)
        # Old behavior: 1 user + 1 merged-assistant. New: 1 user + 2 assistants.
        assert [m["role"] for m in history] == ["user", "assistant", "assistant"]
        assert history[1]["content"] == "I'll create that."
        assert history[2]["content"] == "Task created successfully."

    def test_multi_invocation_history_preserves_iteration_boundaries(self):
        """Each invocation's iterations land in their own assistant messages."""
        parts = [
            _make_part("user", "Create task A", seq=101, parent_call_id="inv1"),
            _make_part("agent_text", "Working on it...", seq=105, parent_call_id="inv1", call_id="inv1"),
            _make_part("agent_text", "Task A created.", seq=110, parent_call_id="inv1", call_id="inv1"),
            _make_part("user", "Now create task B", seq=201, parent_call_id="inv2"),
            _make_part("agent_text", "On it.", seq=205, parent_call_id="inv2", call_id="inv2"),
            _make_part("agent_text", "Task B created.", seq=210, parent_call_id="inv2", call_id="inv2"),
            _make_part("user", "What tasks exist?", seq=301, parent_call_id="inv3"),
        ]
        history = build_sub_agent_scoped_history(parts)
        assert [m["role"] for m in history] == [
            "user",
            "assistant",
            "assistant",
            "user",
            "assistant",
            "assistant",
            "user",
        ]
        assert history[1]["content"] == "Working on it..."
        assert history[2]["content"] == "Task A created."
        assert history[4]["content"] == "On it."
        assert history[5]["content"] == "Task B created."

    def test_empty_parts(self):
        assert build_sub_agent_scoped_history([]) == []
        assert build_sub_agent_scoped_history(None) == []

    def test_unrelated_part_types_ignored(self):
        """sub_agent_request / system_event rows aren't part of the LLM history."""
        parts = [
            _make_part("user", "Do something", seq=101, parent_call_id="inv1"),
            _make_part("agent_text", "Will do.", seq=105, parent_call_id="inv1", call_id="inv1"),
            _make_part("system_event", "<system_events>x</system_events>", seq=106, parent_call_id="inv1"),
            _make_part("agent_text", "Done.", seq=110, parent_call_id="inv1", call_id="inv1"),
        ]
        history = build_sub_agent_scoped_history(parts)
        assert len(history) == 3
        assert history[0]["role"] == "user"
        assert history[1] == {"role": "assistant", "content": "Will do."}
        assert history[2] == {"role": "assistant", "content": "Done."}


class TestInitialSeqPropagation:
    """Verify that sub-agent.run() receives initial_seq from the parent context."""

    @pytest.fixture(autouse=True)
    def _clear_services(self):
        ServiceRegistry.clear()

        class _DummyLLM:
            pass

        ServiceRegistry.register("llm_service", _DummyLLM())
        yield
        clear_context()
        ServiceRegistry.clear()

    @pytest.fixture
    def _background_execution_context(self, monkeypatch):
        monkeypatch.setenv("INTERNAL_API_TOKEN", "test-internal-token")
        set_full_context(
            bearer_token="foreground-token-not-persisted",
            tenant_id="tenant_component",
            user_id="auth0|component-user",
            agent_id="agent_component",
        )
        yield
        clear_context()

    @pytest.mark.asyncio
    async def test_call_sub_agent_passes_initial_seq(self):
        """call_sub_agent() must forward parent seq so parts order correctly."""

        class SeqCapturingSub(SubAgent):
            captured_initial_seq: int | None = None

            async def _do(self, _input, context, **_kwargs):
                SeqCapturingSub.captured_initial_seq = context.initial_seq
                yield Event.delta(
                    call_id=context.call_id,
                    content={"final_response": "ok", "tool_calls": []},
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id,
                    metadata=context.metadata,
                )

        master = Agent(name="Master")
        sub = SeqCapturingSub(name="CaptureSub", description="test")
        master.register_sub_agent(sub)

        parent_ctx = ExecutionContext(
            call_id=build_call_id("master"),
            stream=True,
            verbose=True,
            conversation_id="conv_seq",
            message_id="m1",
            conversation_history=[],
        )
        # Advance the parent's seq to a non-zero value
        for _ in range(50):
            parent_ctx.next_seq()

        parent_seq_before = parent_ctx.seq_counter

        with patch(
            "framework.services.conversation_service.ConversationService.get_sub_agent_history",
            new_callable=AsyncMock,
            return_value=[],
        ):
            async for _ in master.call_sub_agent("CaptureSub", "hello", parent_ctx):
                pass

        assert SeqCapturingSub.captured_initial_seq is not None
        assert SeqCapturingSub.captured_initial_seq >= parent_seq_before

    @pytest.mark.asyncio
    async def test_tool_executor_blocking_sub_agent_passes_initial_seq(self):
        """ToolExecutor blocking path must pass parent seq to sub-agent.run()."""

        setup_order: list[str] = []

        class SeqCapturingSub(SubAgent):
            captured_initial_seq: int | None = None
            captured_kwargs: dict[str, object] = {}

            async def _do(self, _input, context, **kwargs):
                setup_order.append("sub_agent")
                SeqCapturingSub.captured_initial_seq = context.initial_seq
                SeqCapturingSub.captured_kwargs = kwargs
                yield Event.delta(
                    call_id=context.call_id,
                    content={"final_response": "ok", "tool_calls": []},
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id,
                    metadata=context.metadata,
                )

        master = Agent(name="MasterBlocking")
        sub = SeqCapturingSub(name="CaptureSubBlocking", description="test")
        master.register_sub_agent(sub)

        context = ExecutionContext(
            call_id=build_call_id("parent"),
            stream=True,
            verbose=False,
            conversation_id="conv_tool_executor_blocking",
            message_id="m1",
            conversation_history=[],
        )
        for _ in range(40):
            context.next_seq()
        parent_seq_before = context.seq_counter

        executor = ToolExecutor(
            tool_manager=master.tool_manager,
            memory_manager=master.memory_manager,
            agent_name=master.name,
        )
        tool_calls = [
            {
                "id": "call_blocking_sub_agent",
                "type": "function",
                "function": {
                    "name": "CaptureSubBlocking",
                    "arguments": '{"message":"hello","blocking":true}',
                },
            }
        ]
        get_history = AsyncMock(return_value=([], []))

        async def _start_execution_part(**_kwargs):
            await asyncio.sleep(0.01)
            setup_order.append("start")

        async def _record_delegated_query(**_kwargs):
            setup_order.append("delegated")

        with (
            patch(
                "framework.agents.tool_executor.get_sub_agent_scoped_history_cached",
                get_history,
            ),
            patch(
                "framework.agents.tool_executor.ExecutionService.start_execution_part",
                _start_execution_part,
            ),
            patch(
                "framework.agents.tool_executor.ExecutionService.record_delegated_query",
                _record_delegated_query,
            ),
            patch(
                "framework.agents.tool_executor.ExecutionService.complete_execution_part",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            async for _ in executor.execute(
                tool_calls=tool_calls,
                context=context,
                content="",
                max_tokens=321,
                top_p=0.55,
                frequency_penalty=-0.25,
                presence_penalty=0.75,
                reasoning_effort="high",
            ):
                pass

        expected_initial_seq = parent_seq_before + 2  # start_execution + delegated_query
        assert SeqCapturingSub.captured_initial_seq == expected_initial_seq
        assert get_history.await_args.kwargs["before_seq"] == parent_seq_before
        assert SeqCapturingSub.captured_kwargs.get("max_tokens") == 321
        assert SeqCapturingSub.captured_kwargs.get("top_p") == 0.55
        assert SeqCapturingSub.captured_kwargs.get("frequency_penalty") == -0.25
        assert SeqCapturingSub.captured_kwargs.get("presence_penalty") == 0.75
        assert SeqCapturingSub.captured_kwargs.get("reasoning_effort") == "high"
        assert setup_order[-1] == "sub_agent"
        assert set(setup_order[:2]) == {"start", "delegated"}

    @pytest.mark.asyncio
    async def test_tool_executor_non_blocking_passes_initial_seq_to_batch_job(self, _background_execution_context):
        """ToolExecutor non-blocking path must persist the worker dispatch payload."""

        class NoopSub(SubAgent):
            async def _do(self, _input, context, **_kwargs):
                yield Event.delta(
                    call_id=context.call_id,
                    content="ok",
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id,
                    metadata=context.metadata,
                )

        master = Agent(name="MasterNonBlocking")
        sub = NoopSub(name="CaptureSubNonBlocking", description="test")
        master.register_sub_agent(sub)

        context = ExecutionContext(
            call_id=build_call_id("parent_nb"),
            stream=True,
            verbose=False,
            conversation_id="conv_tool_executor_non_blocking",
            message_id="m1",
            conversation_history=[],
        )
        for _ in range(30):
            context.next_seq()
        parent_seq_before = context.seq_counter

        executor = ToolExecutor(
            tool_manager=master.tool_manager,
            memory_manager=master.memory_manager,
            agent_name=master.name,
        )
        tool_calls = [
            {
                "id": "call_non_blocking_sub_agent",
                "type": "function",
                "function": {
                    "name": "CaptureSubNonBlocking",
                    "arguments": (
                        '{"message":"hello","blocking":false,"voice":"friendly","style":"balanced","verbosity":"low"}'
                    ),
                },
            }
        ]
        setup_order: list[str] = []

        async def _start_execution_part(**_kwargs):
            await asyncio.sleep(0.01)
            setup_order.append("start")

        async def _record_delegated_query(**_kwargs):
            setup_order.append("delegated")

        async def _create_job(**_kwargs):
            setup_order.append("create_job")

        create_job_mock = AsyncMock(side_effect=_create_job)
        with (
            patch(
                "framework.agents.tool_executor.get_sub_agent_scoped_history_cached",
                new_callable=AsyncMock,
                return_value=([], []),
            ),
            patch(
                "framework.agents.tool_executor.ExecutionService.start_execution_part",
                _start_execution_part,
            ),
            patch(
                "framework.agents.tool_executor.ExecutionService.record_delegated_query",
                _record_delegated_query,
            ),
            patch(
                "framework.agents.tool_executor.ExecutionService.complete_execution_part",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "framework.agents.tool_executor.get_status",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "framework.agents.tool_executor.create_job",
                create_job_mock,
            ),
        ):
            async for _ in executor.execute(
                tool_calls=tool_calls,
                context=context,
                content="",
                max_tokens=222,
                top_p=0.42,
                frequency_penalty=0.1,
                presence_penalty=-0.4,
                reasoning_effort="medium",
            ):
                pass

        expected_min_initial_seq = parent_seq_before + 2  # start_execution + delegated_query
        metadata = create_job_mock.await_args.kwargs["metadata"]
        payload = metadata.config
        assert payload["initial_seq"] is not None
        assert payload["initial_seq"] >= expected_min_initial_seq
        assert payload["max_tokens"] == 222
        assert payload["top_p"] == 0.42
        assert payload["frequency_penalty"] == 0.1
        assert payload["presence_penalty"] == -0.4
        assert payload["reasoning_effort"] == "medium"
        assert payload["voice"] == "friendly"
        assert payload["style"] == "balanced"
        assert payload["verbosity"] == "low"
        assert len(setup_order) == 3
        assert setup_order[-1] == "create_job"
        assert set(setup_order[:2]) == {"start", "delegated"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("blocking", [True, False])
    async def test_tool_executor_sub_agent_setup_failure_blocks_dispatch(self, blocking, _background_execution_context):
        """Sub-agents must not start when their scoped setup cannot be recorded."""

        class DispatchCapturingSub(SubAgent):
            run_count = 0

            async def _do(self, _input, context, **_kwargs):
                DispatchCapturingSub.run_count += 1
                yield Event.delta(
                    call_id=context.call_id,
                    content={"final_response": "should not run", "tool_calls": []},
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id,
                    metadata=context.metadata,
                )

        master = Agent(name=f"MasterSetupFailure{blocking}")
        sub = DispatchCapturingSub(name=f"SetupFailureSub{blocking}", description="test")
        master.register_sub_agent(sub)

        context = ExecutionContext(
            call_id=build_call_id("parent_setup_failure"),
            stream=True,
            verbose=False,
            conversation_id="conv_tool_executor_setup_failure",
            message_id="m1",
            conversation_history=[],
        )
        executor = ToolExecutor(
            tool_manager=master.tool_manager,
            memory_manager=master.memory_manager,
            agent_name=master.name,
        )
        tool_calls = [
            {
                "id": "call_setup_failure_sub_agent",
                "type": "function",
                "function": {
                    "name": sub.name,
                    "arguments": f'{{"message":"hello","blocking":{str(blocking).lower()}}}',
                },
            }
        ]
        create_job_mock = AsyncMock()

        with (
            patch(
                "framework.agents.tool_executor.get_sub_agent_scoped_history_cached",
                new_callable=AsyncMock,
                return_value=([], []),
            ),
            patch(
                "framework.agents.tool_executor.ExecutionService.start_execution_part",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "framework.agents.tool_executor.ExecutionService.record_delegated_query",
                new_callable=AsyncMock,
                side_effect=RuntimeError("delegated query write failed"),
            ),
            patch(
                "framework.agents.tool_executor.get_status",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch("framework.agents.tool_executor.create_job", create_job_mock),
            patch("framework.agents.tool_executor.enqueue_outbox", new_callable=AsyncMock, return_value="outbox"),
        ):
            events = [event async for event in executor.execute(tool_calls=tool_calls, context=context, content="")]

        assert DispatchCapturingSub.run_count == 0
        create_job_mock.assert_not_awaited()
        error_events = [event for event in events if event.type == EventType.ERROR]
        assert error_events
        assert error_events[0].content["error_type"] == "SubAgentSetupPersistenceError"

    @pytest.mark.asyncio
    async def test_parallel_sub_agent_calls_share_parent_batch_history_cutoff(self):
        """Sibling delegations from one assistant tool batch must not enter each other's scoped history."""

        class NoopSub(SubAgent):
            async def _do(self, _input, context, **_kwargs):
                yield Event.delta(
                    call_id=context.call_id,
                    content={"final_response": "ok", "tool_calls": []},
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id,
                    metadata=context.metadata,
                )

        master = Agent(name="MasterParallelCutoff")
        sub = NoopSub(name="ParallelCutoffSub", description="test")
        master.register_sub_agent(sub)

        context = ExecutionContext(
            call_id=build_call_id("parent_parallel_cutoff"),
            stream=True,
            verbose=False,
            conversation_id="conv_parallel_cutoff",
            message_id="m1",
            conversation_history=[],
        )
        for _ in range(90):
            context.next_seq()
        parent_seq_before = context.seq_counter

        executor = ToolExecutor(
            tool_manager=master.tool_manager,
            memory_manager=master.memory_manager,
            agent_name=master.name,
        )
        tool_calls = [
            {
                "id": "parallel_sub_1",
                "type": "function",
                "function": {"name": "ParallelCutoffSub", "arguments": '{"message":"first","blocking":true}'},
            },
            {
                "id": "parallel_sub_2",
                "type": "function",
                "function": {"name": "ParallelCutoffSub", "arguments": '{"message":"second","blocking":true}'},
            },
        ]
        seen_before_seq: list[int] = []

        async def _get_history(**kwargs):
            seen_before_seq.append(kwargs["before_seq"])
            await asyncio.sleep(0)
            return [], []

        with (
            patch("framework.agents.tool_executor.get_sub_agent_scoped_history_cached", _get_history),
            patch(
                "framework.agents.tool_executor.ExecutionService.start_execution_part",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "framework.agents.tool_executor.ExecutionService.record_delegated_query",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "framework.agents.tool_executor.ExecutionService.complete_execution_part",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            async for _ in executor.execute(tool_calls=tool_calls, context=context, content=""):
                pass

        assert seen_before_seq
        assert set(seen_before_seq) == {parent_seq_before}

    @pytest.mark.asyncio
    async def test_process_sub_agent_job_forwards_initial_seq_to_sub_agent_run(self):
        """Batch processor must forward initial_seq into sub_agent.run()."""

        class SeqCapturingBatchSub(SubAgent):
            captured_initial_seq: int | None = None
            captured_kwargs: dict[str, object] = {}

            async def _do(self, _input, context, **kwargs):
                SeqCapturingBatchSub.captured_initial_seq = context.initial_seq
                SeqCapturingBatchSub.captured_kwargs = kwargs
                yield Event.delta(
                    call_id=context.call_id,
                    content={"final_response": "ok", "tool_calls": []},
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id,
                    metadata=context.metadata,
                )

        sub = SeqCapturingBatchSub(name="CaptureSubBatch", description="test")

        with (
            patch("framework.batch.processor.mark_processing", new_callable=AsyncMock, return_value=True),
            patch("framework.batch.processor.save_results", new_callable=AsyncMock, return_value=None),
            patch("framework.batch.processor.mark_completed", new_callable=AsyncMock, return_value=True),
            patch("framework.batch.processor.mark_failed", new_callable=AsyncMock, return_value=None),
            patch("framework.batch.processor.mark_cancelled", new_callable=AsyncMock, return_value=None),
            patch(
                "framework.batch.processor.ExecutionService.complete_execution_part",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            await process_sub_agent_job(
                job_id="job_seq_forwarding",
                sub_agent=sub,
                raw_args='{"message":"hello","blocking":false}',
                tool_call_id="call_batch_sub_agent",
                tool_name="CaptureSubBatch",
                conversation_id=None,
                message_id="m1",
                parent_call_id="parent_call",
                root_call_id="root_call",
                scoped_history=[],
                initial_seq=777,
                max_tokens=444,
                top_p=0.9,
                frequency_penalty=0.2,
                presence_penalty=-0.2,
                reasoning_effort="low",
                voice="professional",
                style="step-by-step",
                verbosity="high",
            )

        assert SeqCapturingBatchSub.captured_initial_seq == 777
        assert SeqCapturingBatchSub.captured_kwargs.get("max_tokens") == 444
        assert SeqCapturingBatchSub.captured_kwargs.get("top_p") == 0.9
        assert SeqCapturingBatchSub.captured_kwargs.get("frequency_penalty") == 0.2
        assert SeqCapturingBatchSub.captured_kwargs.get("presence_penalty") == -0.2
        assert SeqCapturingBatchSub.captured_kwargs.get("reasoning_effort") == "low"
        assert SeqCapturingBatchSub.captured_kwargs.get("verbosity") == "high"
        request_context = SeqCapturingBatchSub.captured_kwargs.get("request_context")
        assert isinstance(request_context, RuntimeContext)
        assert request_context.agent_response_preferences == {
            "voice": "professional",
            "style": "step-by-step",
            "verbosity": "high",
        }


class _RecordingSub(SubAgent):
    """No-op sub-agent that records the scoped history it was handed."""

    received_histories: list[list[dict[str, object]]] = []
    mutate_nested_history: bool = False

    async def _do(self, _input, context, **_kwargs):
        _RecordingSub.received_histories.append(context.conversation_history)
        if _RecordingSub.mutate_nested_history and len(_RecordingSub.received_histories) == 1:
            for message in context.conversation_history:
                thinking_blocks = message.get("thinking_blocks")
                if isinstance(thinking_blocks, list) and thinking_blocks:
                    thinking_blocks[0]["thinking"] = "mutated by first delegation"
                    break
        yield Event.delta(
            call_id=context.call_id,
            content={"final_response": "ok", "tool_calls": []},
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
        )


class TestScopedHistoryMemoization:
    """Repeated delegations to the same sub-agent at the same before_seq within
    a single ToolExecutor (one Agent._do() run) must reuse the parsed scoped
    history: the DB read is skipped and the O(parts) rebuild runs at most once.
    """

    @pytest.fixture(autouse=True)
    def _clear_services(self):
        ServiceRegistry.clear()

        class _DummyLLM:
            pass

        ServiceRegistry.register("llm_service", _DummyLLM())
        _RecordingSub.received_histories = []
        _RecordingSub.mutate_nested_history = False
        yield
        ServiceRegistry.clear()

    @staticmethod
    def _tool_calls(name: str, call_id: str) -> list[dict[str, object]]:
        return [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": '{"message":"hello","blocking":true}'},
            }
        ]

    @pytest.mark.asyncio
    async def test_second_delegation_reuses_parsed_scoped_history(self):
        master = Agent(name="MemoMaster")
        sub = _RecordingSub(name="MemoSub", description="test")
        master.register_sub_agent(sub)

        prior_parts = [
            _make_part("user", "First question", seq=10, parent_call_id="inv1"),
            _make_part(
                "agent_text",
                "First answer",
                seq=12,
                parent_call_id="inv1",
                call_id="inv1",
                extra_metadata={"thinking_blocks": [{"type": "thinking", "thinking": "original nested block"}]},
            ),
        ]
        _RecordingSub.mutate_nested_history = True

        # One ToolExecutor == one Agent._do() run; the memo lives here.
        executor = ToolExecutor(
            tool_manager=master.tool_manager,
            memory_manager=master.memory_manager,
            agent_name=master.name,
        )

        get_history = AsyncMock(return_value=build_sub_agent_scoped_history_with_seq_map(prior_parts))

        def _fresh_context(seq_start: int) -> ExecutionContext:
            ctx = ExecutionContext(
                call_id=build_call_id("memo_parent"),
                stream=True,
                verbose=False,
                conversation_id="conv_memo",
                message_id="m1",
                conversation_history=[],
            )
            for _ in range(seq_start):
                ctx.next_seq()
            return ctx

        with (
            patch(
                "framework.agents.tool_executor.get_sub_agent_scoped_history_cached",
                get_history,
            ),
            patch(
                "framework.agents.tool_executor.ExecutionService.start_execution_part",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "framework.agents.tool_executor.ExecutionService.record_delegated_query",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "framework.agents.tool_executor.ExecutionService.complete_execution_part",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            # Two turns of the same run. Both contexts start at the same seq so
            # both sub-agent dispatches capture the same before_seq, producing
            # a hit in the per-sub-agent latest-snapshot memo.
            ctx1 = _fresh_context(100)
            async for _ in executor.execute(tool_calls=self._tool_calls("MemoSub", "c1"), context=ctx1):
                pass

            ctx2 = _fresh_context(100)
            async for _ in executor.execute(tool_calls=self._tool_calls("MemoSub", "c2"), context=ctx2):
                pass

        # Scoped history lookup happened exactly once (skipped on the memo hit).
        assert get_history.await_count == 1
        # Both delegations received the scoped history (same content)...
        assert len(_RecordingSub.received_histories) == 2
        first, second = _RecordingSub.received_histories
        assert second == [
            {"role": "user", "content": "First question"},
            {
                "role": "assistant",
                "content": "First answer",
                "thinking_blocks": [{"type": "thinking", "thinking": "original nested block"}],
            },
        ]
        # ...as independent copies — the cached parse must not be aliased so a
        # sub-agent's in-place history mutation can't corrupt the memo.
        assert first is not second
        assert first[1]["thinking_blocks"] is not second[1]["thinking_blocks"]
        assert first[1]["thinking_blocks"][0] is not second[1]["thinking_blocks"][0]
        assert first[1]["thinking_blocks"][0]["thinking"] == "mutated by first delegation"
        assert second[1]["thinking_blocks"][0]["thinking"] == "original nested block"

    @pytest.mark.asyncio
    async def test_distinct_before_seq_rebuilds_again(self):
        """A different before_seq is a cache miss — correctness over reuse: the
        growing transcript must be re-read and re-parsed for the new cutoff,
        while the memo keeps only the latest snapshot for the sub-agent.
        """
        master = Agent(name="MemoMaster2")
        sub = _RecordingSub(name="MemoSub2", description="test")
        master.register_sub_agent(sub)

        prior_parts = [
            _make_part("user", "Q", seq=5, parent_call_id="inv1"),
            _make_part("agent_text", "A", seq=7, parent_call_id="inv1", call_id="inv1"),
        ]
        executor = ToolExecutor(
            tool_manager=master.tool_manager,
            memory_manager=master.memory_manager,
            agent_name=master.name,
        )
        get_history = AsyncMock(return_value=build_sub_agent_scoped_history_with_seq_map(prior_parts))

        def _ctx(seq_start: int) -> ExecutionContext:
            ctx = ExecutionContext(
                call_id=build_call_id("memo_parent2"),
                stream=True,
                verbose=False,
                conversation_id="conv_memo2",
                message_id="m1",
                conversation_history=[],
            )
            for _ in range(seq_start):
                ctx.next_seq()
            return ctx

        with (
            patch(
                "framework.agents.tool_executor.get_sub_agent_scoped_history_cached",
                get_history,
            ),
            patch(
                "framework.agents.tool_executor.ExecutionService.start_execution_part",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "framework.agents.tool_executor.ExecutionService.record_delegated_query",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "framework.agents.tool_executor.ExecutionService.complete_execution_part",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            async for _ in executor.execute(tool_calls=self._tool_calls("MemoSub2", "d1"), context=_ctx(50)):
                pass
            async for _ in executor.execute(tool_calls=self._tool_calls("MemoSub2", "d2"), context=_ctx(80)):
                pass

        # Distinct before_seq → cache miss and two reads, no stale reuse. The
        # memo is still bounded to the latest snapshot for this sub-agent.
        assert get_history.await_count == 2
        last_before_seq = get_history.await_args_list[-1].kwargs["before_seq"]
        assert len(executor._sub_agent_scoped_history_memo) == 1
        assert executor._sub_agent_scoped_history_memo == {
            "MemoSub2": (last_before_seq, _RecordingSub.received_histories[-1], [5, 7])
        }

    @pytest.mark.asyncio
    async def test_out_of_order_concurrent_history_rebuilds_keep_latest_memo(self):
        """Concurrent duplicate sub-agent calls can finish out of order; an
        older cutoff must not overwrite a newer parsed snapshot."""
        master = Agent(name="MemoMasterRace")
        sub = _RecordingSub(name="MemoSubRace", description="test")
        master.register_sub_agent(sub)

        executor = ToolExecutor(
            tool_manager=master.tool_manager,
            memory_manager=master.memory_manager,
            agent_name=master.name,
        )
        seen_before_seq: list[int] = []

        async def _get_history(**kwargs):
            before_seq = kwargs["before_seq"]
            seen_before_seq.append(before_seq)
            if len(seen_before_seq) == 1:
                await asyncio.sleep(0.05)
            return build_sub_agent_scoped_history_with_seq_map(
                [
                    _make_part("user", f"Q {before_seq}", seq=5, parent_call_id="inv1"),
                    _make_part("agent_text", f"A {before_seq}", seq=7, parent_call_id="inv1", call_id="inv1"),
                ]
            )

        def _ctx(seq_start: int, call_id: str) -> ExecutionContext:
            ctx = ExecutionContext(
                call_id=build_call_id(call_id),
                stream=True,
                verbose=False,
                conversation_id="conv_memo_race",
                message_id="m1",
                conversation_history=[],
            )
            for _ in range(seq_start):
                ctx.next_seq()
            return ctx

        async def _run(seq_start: int, call_id: str) -> None:
            async for _ in executor.execute(
                tool_calls=self._tool_calls("MemoSubRace", call_id),
                context=_ctx(seq_start, call_id),
            ):
                pass

        with (
            patch("framework.agents.tool_executor.get_sub_agent_scoped_history_cached", _get_history),
            patch(
                "framework.agents.tool_executor.ExecutionService.start_execution_part",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "framework.agents.tool_executor.ExecutionService.record_delegated_query",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "framework.agents.tool_executor.ExecutionService.complete_execution_part",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            await asyncio.gather(_run(50, "r1"), _run(80, "r2"))

        latest_seq = max(seen_before_seq)
        assert len(executor._sub_agent_scoped_history_memo) == 1
        memo_seq, memoized_history, memoized_seq_map = executor._sub_agent_scoped_history_memo["MemoSubRace"]
        assert memo_seq == latest_seq
        assert memoized_seq_map == [5, 7]
        assert memoized_history[0]["content"] == f"Q {latest_seq}"

    @pytest.mark.asyncio
    async def test_successful_empty_history_is_memoized(self):
        """An empty scoped history is still a successful DB read and should be
        cached so repeated same-cutoff delegations skip the DB.
        """
        master = Agent(name="MemoMasterEmpty")
        sub = _RecordingSub(name="MemoSubEmpty", description="test")
        master.register_sub_agent(sub)

        executor = ToolExecutor(
            tool_manager=master.tool_manager,
            memory_manager=master.memory_manager,
            agent_name=master.name,
        )
        get_history = AsyncMock(return_value=([], []))

        def _ctx() -> ExecutionContext:
            ctx = ExecutionContext(
                call_id=build_call_id("memo_parent_empty"),
                stream=True,
                verbose=False,
                conversation_id="conv_memo_empty",
                message_id="m1",
                conversation_history=[],
            )
            for _ in range(42):
                ctx.next_seq()
            return ctx

        with (
            patch(
                "framework.agents.tool_executor.get_sub_agent_scoped_history_cached",
                get_history,
            ),
            patch(
                "framework.agents.tool_executor.ExecutionService.start_execution_part",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "framework.agents.tool_executor.ExecutionService.record_delegated_query",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "framework.agents.tool_executor.ExecutionService.complete_execution_part",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            async for _ in executor.execute(tool_calls=self._tool_calls("MemoSubEmpty", "e1"), context=_ctx()):
                pass
            async for _ in executor.execute(tool_calls=self._tool_calls("MemoSubEmpty", "e2"), context=_ctx()):
                pass

        assert get_history.await_count == 1
        assert _RecordingSub.received_histories == [[], []]
        before_seq = get_history.await_args.kwargs["before_seq"]
        assert executor._sub_agent_scoped_history_memo == {"MemoSubEmpty": (before_seq, [], [])}
