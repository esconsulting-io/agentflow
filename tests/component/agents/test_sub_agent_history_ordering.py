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

from unittest.mock import AsyncMock, patch

import pytest

from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.agents.tool_executor import ToolExecutor
from framework.batch.processor import process_sub_agent_job
from framework.database.base import ConversationPartData
from framework.models.executable import Event, ExecutionContext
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
    """Verify _build_sub_agent_scoped_history produces correct user→assistant order.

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
        history = Agent._build_sub_agent_scoped_history(parts)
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
        history = Agent._build_sub_agent_scoped_history(parts)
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
        history = Agent._build_sub_agent_scoped_history(parts)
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
        history = Agent._build_sub_agent_scoped_history(parts)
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
        assert Agent._build_sub_agent_scoped_history([]) == []
        assert Agent._build_sub_agent_scoped_history(None) == []

    def test_unrelated_part_types_ignored(self):
        """sub_agent_request / system_event rows aren't part of the LLM history."""
        parts = [
            _make_part("user", "Do something", seq=101, parent_call_id="inv1"),
            _make_part("agent_text", "Will do.", seq=105, parent_call_id="inv1", call_id="inv1"),
            _make_part("system_event", "<system_events>x</system_events>", seq=106, parent_call_id="inv1"),
            _make_part("agent_text", "Done.", seq=110, parent_call_id="inv1", call_id="inv1"),
        ]
        history = Agent._build_sub_agent_scoped_history(parts)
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
        ServiceRegistry.clear()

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

        class SeqCapturingSub(SubAgent):
            captured_initial_seq: int | None = None
            captured_kwargs: dict[str, object] = {}

            async def _do(self, _input, context, **kwargs):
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

        with (
            patch(
                "framework.agents.tool_executor.ConversationService.get_sub_agent_history",
                new_callable=AsyncMock,
                return_value=[],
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
        assert SeqCapturingSub.captured_kwargs.get("max_tokens") == 321
        assert SeqCapturingSub.captured_kwargs.get("top_p") == 0.55
        assert SeqCapturingSub.captured_kwargs.get("frequency_penalty") == -0.25
        assert SeqCapturingSub.captured_kwargs.get("presence_penalty") == 0.75
        assert SeqCapturingSub.captured_kwargs.get("reasoning_effort") == "high"

    @pytest.mark.asyncio
    async def test_tool_executor_non_blocking_passes_initial_seq_to_batch_job(self):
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
                    "arguments": ('{"message":"hello","blocking":false,"voice":"friendly","style":"balanced"}'),
                },
            }
        ]

        with (
            patch(
                "framework.agents.tool_executor.ConversationService.get_sub_agent_history",
                new_callable=AsyncMock,
                return_value=[],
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
            patch(
                "framework.agents.tool_executor.get_status",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "framework.agents.tool_executor.create_job",
                new_callable=AsyncMock,
                return_value=None,
            ) as create_job_mock,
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
                style="concise",
            )

        assert SeqCapturingBatchSub.captured_initial_seq == 777
        assert SeqCapturingBatchSub.captured_kwargs.get("max_tokens") == 444
        assert SeqCapturingBatchSub.captured_kwargs.get("top_p") == 0.9
        assert SeqCapturingBatchSub.captured_kwargs.get("frequency_penalty") == 0.2
        assert SeqCapturingBatchSub.captured_kwargs.get("presence_penalty") == -0.2
        assert SeqCapturingBatchSub.captured_kwargs.get("reasoning_effort") == "low"
        request_context = SeqCapturingBatchSub.captured_kwargs.get("request_context")
        assert isinstance(request_context, dict)
        assert request_context["_agent_response_preferences"] == {
            "voice": "professional",
            "style": "concise",
        }
