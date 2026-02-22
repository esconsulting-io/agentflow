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

import pytest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.agents.tool_executor import ToolExecutor
from framework.batch.processor import process_sub_agent_job
from framework.database.base import ConversationPartData
from framework.models.enums import MessageRole
from framework.models.executable import Event, EventType, ExecutionContext
from framework.services import ServiceRegistry
from framework.utils.kwargs_utils import build_call_id
from framework.utils.datetime_utils import utc_now_naive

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
        part_id=f"p_{seq}_{part_type}",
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
    """Verify _build_sub_agent_scoped_history produces correct user→assistant order."""

    def test_user_before_assistant_single_invocation(self):
        """With the fix, sub-agent text has higher seq than the delegated query."""
        parts = [
            _make_part("user", "What is the status?", seq=101, parent_call_id="inv1"),
            _make_part("agent", "Here is the status.", seq=105, parent_call_id="inv1", call_id="inv1"),
        ]
        history = Agent._build_sub_agent_scoped_history(parts)
        assert len(history) == 2
        assert history[0]["role"] == "user"
        assert history[1]["role"] == "assistant"

    def test_user_before_assistant_two_invocations(self):
        """Across two invocations, the order is user→assistant→user."""
        parts = [
            _make_part("user", "First question", seq=101, parent_call_id="inv1"),
            _make_part("agent", "First answer", seq=105, parent_call_id="inv1", call_id="inv1"),
            _make_part("user", "Follow-up question", seq=201, parent_call_id="inv2"),
        ]
        history = Agent._build_sub_agent_scoped_history(parts)
        assert len(history) == 3
        assert history[0] == {"role": "user", "content": "First question"}
        assert history[1] == {"role": "assistant", "content": "First answer"}
        assert history[2] == {"role": "user", "content": "Follow-up question"}

    def test_consecutive_agent_segments_merged(self):
        """Pre-tool and post-tool text from one invocation merge into one message."""
        parts = [
            _make_part("user", "Create a task", seq=101, parent_call_id="inv1"),
            _make_part("agent", "I'll create that.", seq=105, parent_call_id="inv1", call_id="inv1"),
            _make_part("agent", "Task created successfully.", seq=110, parent_call_id="inv1", call_id="inv1"),
        ]
        history = Agent._build_sub_agent_scoped_history(parts)
        assert len(history) == 2
        assert history[0]["role"] == "user"
        assert history[1]["role"] == "assistant"
        assert history[1]["content"] == "I'll create that.\n\nTask created successfully."

    def test_multi_invocation_with_merged_segments(self):
        """Two invocations, each with multi-turn sub-agent output."""
        parts = [
            _make_part("user", "Create task A", seq=101, parent_call_id="inv1"),
            _make_part("agent", "Working on it...", seq=105, parent_call_id="inv1", call_id="inv1"),
            _make_part("agent", "Task A created.", seq=110, parent_call_id="inv1", call_id="inv1"),
            _make_part("user", "Now create task B", seq=201, parent_call_id="inv2"),
            _make_part("agent", "On it.", seq=205, parent_call_id="inv2", call_id="inv2"),
            _make_part("agent", "Task B created.", seq=210, parent_call_id="inv2", call_id="inv2"),
            _make_part("user", "What tasks exist?", seq=301, parent_call_id="inv3"),
        ]
        history = Agent._build_sub_agent_scoped_history(parts)
        assert len(history) == 5
        assert [m["role"] for m in history] == ["user", "assistant", "user", "assistant", "user"]
        assert history[1]["content"] == "Working on it...\n\nTask A created."
        assert history[3]["content"] == "On it.\n\nTask B created."

    def test_empty_parts(self):
        assert Agent._build_sub_agent_scoped_history([]) == []
        assert Agent._build_sub_agent_scoped_history(None) == []

    def test_tool_parts_excluded(self):
        """Only user and agent parts are included; tool parts are filtered out."""
        parts = [
            _make_part("user", "Do something", seq=101, parent_call_id="inv1"),
            _make_part("agent", "Will do.", seq=105, parent_call_id="inv1", call_id="inv1"),
            _make_part("tool", None, seq=106, parent_call_id="inv1", call_id="t1"),
            _make_part("agent", "Done.", seq=110, parent_call_id="inv1", call_id="inv1"),
        ]
        history = Agent._build_sub_agent_scoped_history(parts)
        assert len(history) == 2
        assert history[0]["role"] == "user"
        assert history[1]["content"] == "Will do.\n\nDone."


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

            async def _do(self, input, context, **kwargs):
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

            async def _do(self, input, context, **kwargs):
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
            sub_agents=master._sub_agents,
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
                max_tokens_override=321,
                top_p_override=0.55,
                frequency_penalty_override=-0.25,
                presence_penalty_override=0.75,
                reasoning_effort="high",
            ):
                pass

        expected_initial_seq = parent_seq_before + 2  # start_execution + delegated_query
        assert SeqCapturingSub.captured_initial_seq == expected_initial_seq
        assert SeqCapturingSub.captured_kwargs.get("max_tokens_override") == 321
        assert SeqCapturingSub.captured_kwargs.get("top_p_override") == 0.55
        assert SeqCapturingSub.captured_kwargs.get("frequency_penalty_override") == -0.25
        assert SeqCapturingSub.captured_kwargs.get("presence_penalty_override") == 0.75
        assert SeqCapturingSub.captured_kwargs.get("reasoning_effort") == "high"

    @pytest.mark.asyncio
    async def test_tool_executor_non_blocking_passes_initial_seq_to_batch_job(self):
        """ToolExecutor non-blocking path must pass initial_seq to process_sub_agent_job."""
        captured_initial_seq: dict[str, int | None] = {"value": None}
        captured_overrides: dict[str, object | None] = {
            "max_tokens_override": None,
            "top_p_override": None,
            "frequency_penalty_override": None,
            "presence_penalty_override": None,
            "reasoning_effort": None,
        }

        class NoopSub(SubAgent):
            async def _do(self, input, context, **kwargs):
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

        async def _fake_process_sub_agent_job(job_id: str, **kwargs):
            captured_initial_seq["value"] = kwargs.get("initial_seq")
            for key in captured_overrides:
                captured_overrides[key] = kwargs.get(key)

        executor = ToolExecutor(
            tool_manager=master.tool_manager,
            sub_agents=master._sub_agents,
            memory_manager=master.memory_manager,
            agent_name=master.name,
        )
        tool_calls = [
            {
                "id": "call_non_blocking_sub_agent",
                "type": "function",
                "function": {
                    "name": "CaptureSubNonBlocking",
                    "arguments": '{"message":"hello","blocking":false}',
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
            ),
            patch(
                "framework.agents.tool_executor.process_sub_agent_job",
                side_effect=_fake_process_sub_agent_job,
            ),
        ):
            async for _ in executor.execute(
                tool_calls=tool_calls,
                context=context,
                content="",
                max_tokens_override=222,
                top_p_override=0.42,
                frequency_penalty_override=0.1,
                presence_penalty_override=-0.4,
                reasoning_effort="medium",
            ):
                pass

        # Give the scheduled background task a chance to run the patched coroutine.
        await asyncio.sleep(0.05)

        expected_min_initial_seq = parent_seq_before + 2  # start_execution + delegated_query
        assert captured_initial_seq["value"] is not None
        assert captured_initial_seq["value"] >= expected_min_initial_seq
        assert captured_overrides["max_tokens_override"] == 222
        assert captured_overrides["top_p_override"] == 0.42
        assert captured_overrides["frequency_penalty_override"] == 0.1
        assert captured_overrides["presence_penalty_override"] == -0.4
        assert captured_overrides["reasoning_effort"] == "medium"

    @pytest.mark.asyncio
    async def test_process_sub_agent_job_forwards_initial_seq_to_sub_agent_run(self):
        """Batch processor must forward initial_seq into sub_agent.run()."""

        class SeqCapturingBatchSub(SubAgent):
            captured_initial_seq: int | None = None
            captured_kwargs: dict[str, object] = {}

            async def _do(self, input, context, **kwargs):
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
                max_tokens_override=444,
                top_p_override=0.9,
                frequency_penalty_override=0.2,
                presence_penalty_override=-0.2,
                reasoning_effort="low",
            )

        assert SeqCapturingBatchSub.captured_initial_seq == 777
        assert SeqCapturingBatchSub.captured_kwargs.get("max_tokens_override") == 444
        assert SeqCapturingBatchSub.captured_kwargs.get("top_p_override") == 0.9
        assert SeqCapturingBatchSub.captured_kwargs.get("frequency_penalty_override") == 0.2
        assert SeqCapturingBatchSub.captured_kwargs.get("presence_penalty_override") == -0.2
        assert SeqCapturingBatchSub.captured_kwargs.get("reasoning_effort") == "low"
