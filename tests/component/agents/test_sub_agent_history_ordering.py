"""
Regression tests for sub-agent scoped history ordering.

The delegated query (user part) is written by the parent ExecutionContext
and the sub-agent's text response (agent part) is written by the sub-agent's
own context. Both must use globally monotonic seq values so that
get_sub_agent_history_parts() returns them in the correct chronological
order: user first, then assistant.

Each sub-agent dispatch reserves a disjoint conversation seq block: the block
start carries the delegated query and the child runs from block_start + 1, so
the delegated query sorts before the child transcript and parallel sibling
dispatches never overlap on the (conversation_id, seq) unique index.
"""

import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest

from framework.agents._models import LLMCallOverrides
from framework.agents.agent import Agent
from framework.agents.history_rebuilder import build_sub_agent_scoped_history
from framework.agents.message_seq import SEQ_KEY, strip_seq_keys
from framework.agents.sub_agent import SubAgent
from framework.agents.tool_executor import ToolExecutor
from framework.batch.processor import process_sub_agent_job
from framework.context.tool_context import clear_context
from framework.database.base import ConversationPartData
from framework.execution.runtime_context import RuntimeContext
from framework.llm.model_registry import ReasoningConfig
from framework.models.executable import Event, EventType, ExecutionContext
from framework.services import ServiceRegistry
from framework.services.conversation_service import ConversationService
from framework.utils.datetime_utils import utc_now_naive
from framework.utils.kwargs_utils import build_call_id
from tests.fixtures.batch_jobs import make_batch_job_ownership
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.utils.agent_dispatch import execute_agent_sub_agent

pytestmark = [
    pytest.mark.core,
    pytest.mark.sub_agents,
]

CONV_ID = "conv_ordering_test"


def _delegated_user_text(message: dict) -> str:
    """Assert the delegated user turn carries its ``<sent_at/>`` anchor; return the text after it."""
    anchor, separator, body = str(message["content"]).partition("\n\n")
    assert anchor.startswith('<turn_context>\n<sent_at utc="')
    assert separator == "\n\n"
    return body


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


def _prior_history_with_sub_agent_segment(tool_name: str) -> list[dict[str, object]]:
    """Seed a root history that already contains a prior sub-agent segment.

    With a prior assistant tool-call to ``tool_name`` carrying a ``_seq``, the
    known-empty fast path cannot prove emptiness, so the executor reads scoped
    history from the DB (the cache helper under test). This mirrors a real
    second sub-agent invocation; a first invocation legitimately fast-paths.
    """
    return [
        {"role": "user", "content": "earlier turn", SEQ_KEY: 1},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "prior_call", "type": "function", "function": {"name": tool_name, "arguments": "{}"}}
            ],
            SEQ_KEY: 2,
        },
        {"role": "tool", "tool_call_id": "prior_call", "name": tool_name, "content": "prior result", SEQ_KEY: 3},
    ]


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
        assert [_delegated_user_text(history[0]), history[1]["content"], _delegated_user_text(history[2])] == [
            "First question",
            "First answer",
            "Follow-up question",
        ]
        assert [m["role"] for m in history] == ["user", "assistant", "user"]
        assert [m[SEQ_KEY] for m in history] == [101, 105, 201]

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
        assert strip_seq_keys(history)[1] == {"role": "assistant", "content": "Will do."}
        assert strip_seq_keys(history)[2] == {"role": "assistant", "content": "Done."}


class TestInitialSeqPropagation:
    """Verify that sub-agent.run() receives initial_seq from the parent context."""

    @pytest.fixture(autouse=True)
    def _reserve_child_seq_block(self):
        # ToolExecutor now reserves a disjoint child seq block per sub-agent.
        # Hand out distinct, monotonically increasing starts without a DB.
        counter = {"next": 500_000}

        async def _reserve(_conversation_id, block_size=None):
            start = counter["next"]
            counter["next"] += 100_000
            return start

        with patch(
            "framework.services.conversation_service.ConversationService.reserve_conversation_part_seq_block",
            side_effect=_reserve,
        ):
            yield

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
        set_full_context_fixture(
            bearer_token="foreground-token-not-persisted",
            tenant_id="tenant_component",
            user_id=canonical_test_user_id("auth0|component-user"),
            agent_id="agent_component",
        )
        yield
        clear_context()

    @pytest.mark.asyncio
    async def test_tool_executor_sub_agent_dispatch_passes_initial_seq(self):
        """ToolExecutor must forward parent seq so parts order correctly."""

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
            persist_trace_phases=True,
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
            async for _ in execute_agent_sub_agent(master, "CaptureSub", "hello", parent_ctx):
                pass

        assert SeqCapturingSub.captured_initial_seq is not None
        assert SeqCapturingSub.captured_initial_seq >= parent_seq_before

    @pytest.mark.asyncio
    async def test_tool_executor_blocking_sub_agent_passes_initial_seq(self):
        """ToolExecutor blocking path must pass parent seq to sub-agent.run()."""

        setup_order: list[str] = []

        class SeqCapturingSub(SubAgent):
            captured_initial_seq: int | None = None
            captured_seq_block_end: int | None = None
            captured_persist_trace_phases: bool | None = None
            captured_kwargs: dict[str, object] = {}

            async def _do(self, _input, context, **kwargs):
                setup_order.append("sub_agent")
                SeqCapturingSub.captured_initial_seq = context.initial_seq
                SeqCapturingSub.captured_seq_block_end = context.seq_block_end
                SeqCapturingSub.captured_persist_trace_phases = context.persist_trace_phases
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
            conversation_history=_prior_history_with_sub_agent_segment("CaptureSubBlocking"),
            persist_trace_phases=True,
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
        dispatch_setup_timeline: list[str] = []

        get_history_kwargs: dict[str, object] = {}

        async def _get_history(**kwargs):
            get_history_kwargs.update(kwargs)
            dispatch_setup_timeline.append("history_start")
            await asyncio.sleep(0)
            dispatch_setup_timeline.append("history_end")
            return []

        async def _start_execution_part(**_kwargs):
            await asyncio.sleep(0.01)
            dispatch_setup_timeline.append("start_write")
            setup_order.append("start")

        async def _record_delegated_query(**_kwargs):
            dispatch_setup_timeline.append("delegated_write")
            setup_order.append("delegated")

        reserved_block_start = 100_000
        reserved_block_sizes: list[int] = []

        async def _reserve_block(_conversation_id, block_size):
            reserved_block_sizes.append(block_size)
            dispatch_setup_timeline.append("reserve_start")
            await asyncio.sleep(0.01)
            dispatch_setup_timeline.append("reserve_end")
            return reserved_block_start

        with (
            patch(
                "framework.agents.tool_executor.get_sub_agent_scoped_history_cached",
                _get_history,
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
                "framework.services.conversation_service.ConversationService.reserve_conversation_part_seq_block",
                _reserve_block,
            ),
        ):
            async for _ in executor.execute(
                tool_calls=tool_calls,
                context=context,
                content="",
                params=LLMCallOverrides(
                    max_tokens=321,
                    top_p=0.55,
                    frequency_penalty=-0.25,
                    presence_penalty=0.75,
                    reasoning=ReasoningConfig(mode="effort", effort="high"),
                ),
            ):
                pass

        # A disjoint child seq block is reserved per sibling. The block start is
        # used for the delegated query, and the child runs from block_start + 1
        # so its first part sorts after the delegated query and inside the block.
        assert SeqCapturingSub.captured_initial_seq == reserved_block_start + 1
        # One reservation holds the child's block and then the parent's own.
        block_size = ConversationService.DEFAULT_SEQ_BLOCK_SIZE
        assert reserved_block_sizes == [2 * block_size]
        assert SeqCapturingSub.captured_seq_block_end == reserved_block_start + block_size
        assert context.seq_block_end == reserved_block_start + 2 * block_size
        assert reserved_block_start + block_size <= context.seq_counter < context.seq_block_end
        assert SeqCapturingSub.captured_persist_trace_phases is True
        assert get_history_kwargs["before_seq"] == parent_seq_before
        assert dispatch_setup_timeline.index("history_start") < dispatch_setup_timeline.index("reserve_end")
        assert dispatch_setup_timeline.index("reserve_start") < dispatch_setup_timeline.index("history_end")
        assert dispatch_setup_timeline.index("history_end") < dispatch_setup_timeline.index("delegated_write")
        assert dispatch_setup_timeline.index("reserve_end") < dispatch_setup_timeline.index("delegated_write")
        assert SeqCapturingSub.captured_kwargs.get("max_tokens") == 321
        assert SeqCapturingSub.captured_kwargs.get("top_p") == 0.55
        assert SeqCapturingSub.captured_kwargs.get("frequency_penalty") == -0.25
        assert SeqCapturingSub.captured_kwargs.get("presence_penalty") == 0.75
        assert SeqCapturingSub.captured_kwargs.get("reasoning") is None
        assert "reasoning_effort" not in SeqCapturingSub.captured_kwargs
        assert setup_order[-1] == "sub_agent"
        assert set(setup_order[:2]) == {"start", "delegated"}

    @pytest.mark.asyncio
    async def test_tool_executor_non_blocking_passes_initial_seq_to_batch_job(self, _background_execution_context):
        """ToolExecutor non-blocking path must persist the worker dispatch payload."""

        class NoopSub(SubAgent):
            def get_display_metadata(self):
                return {
                    "display_name": "Implementation reviewer",
                    "icon": "cpu_chip",
                    "icon_color": "purple",
                }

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
            persist_trace_phases=True,
        )
        for _ in range(30):
            context.next_seq()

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
        reserved_block_start = 200_000
        reserve_block = AsyncMock(return_value=reserved_block_start)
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
            patch(
                "framework.services.conversation_service.ConversationService.reserve_conversation_part_seq_block",
                reserve_block,
            ),
        ):
            async for _ in executor.execute(
                tool_calls=tool_calls,
                context=context,
                content="",
                params=LLMCallOverrides(
                    max_tokens=222,
                    top_p=0.42,
                    frequency_penalty=0.1,
                    presence_penalty=-0.4,
                    reasoning=ReasoningConfig(mode="effort", effort="medium"),
                ),
            ):
                pass

        metadata = create_job_mock.await_args.kwargs["metadata"]
        payload = metadata.config
        # The child runs from block_start + 1 (block_start is the delegated query
        # slot); that value is forwarded as the worker's initial_seq.
        assert payload["initial_seq"] == reserved_block_start + 1
        assert payload["max_tokens"] == 222
        assert payload["top_p"] == 0.42
        assert payload["frequency_penalty"] == 0.1
        assert payload["presence_penalty"] == -0.4
        assert payload["reasoning"] is None
        assert "reasoning_effort" not in payload
        assert payload["persist_trace_phases"] is True
        assert payload["voice"] == "friendly"
        assert payload["style"] == "balanced"
        assert payload["verbosity"] == "low"
        assert payload["display_name"] == "Implementation reviewer"
        assert payload["display_icon"] == "cpu_chip"
        assert payload["display_icon_color"] == "purple"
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
                "framework.services.conversation_service.ConversationService.reserve_conversation_part_seq_block",
                new_callable=AsyncMock,
                return_value=300_000,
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
            conversation_history=_prior_history_with_sub_agent_segment("ParallelCutoffSub"),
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
            return []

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
    @pytest.mark.parametrize("sibling_count", [2, 3])
    @pytest.mark.parametrize("blocking", [True, False])
    async def test_parallel_sibling_sub_agents_get_disjoint_seq_blocks(
        self, sibling_count, blocking, _background_execution_context
    ):
        """Sibling sub-agents from one assistant turn must get collision-free seqs.

        This faithfully simulates the PRODUCTION reservation: the conversation's
        DB seq column and ``context.seq_counter`` share one numbering space, and
        ``reserve_conversation_part_seq_block`` advances that column by the block
        size and returns the prior value. The parent context starts at the same
        column value, so a ``next_seq()`` taken between siblings can land exactly
        on a later sibling's reserved ``block_start`` — the collision the fix
        must prevent. (The old code, which drew ``delegated_query_seq`` from
        ``context.next_seq()`` and ran the child from ``block_start``, produced
        ``delegated_query_seq == block_start == child_initial_seq`` for a later
        sibling under this reservation and would fail the assertions below.)

        For every dispatch we assert the strict ordering that keeps scoped
        history correct and sibling ranges disjoint::

            delegated_query_seq < child_initial_seq < next_sibling_block_start

        and that no two persisted seqs (delegated queries + child first parts)
        ever coincide.
        """
        block_size = 65536
        # Single shared counter == the conversation's ``next_conversation_part_seq``
        # DB column. The parent context and every reservation draw from it.
        db_counter = {"next": 10}

        async def _reserve(_conversation_id, block_size=block_size):
            start = db_counter["next"]
            db_counter["next"] += block_size
            return start

        # Map call_id -> the child's initial_seq so we can pair it with the
        # delegated_query_seq recorded for the same dispatch.
        child_initial_by_call: dict[str, int] = {}
        delegated_seq_by_call: dict[str, int] = {}

        class SeqCapturingSub(SubAgent):
            async def _do(self, _input, context, **_kwargs):
                # The child's call_id is the dispatching tool_call_id; its first
                # persisted part draws from initial_seq.
                child_initial_by_call[context.call_id] = context.next_seq()
                yield Event.delta(
                    call_id=context.call_id,
                    content={"final_response": "ok", "tool_calls": []},
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id,
                    metadata=context.metadata,
                )

        master = Agent(name="MasterSiblingBlocks")
        sub = SeqCapturingSub(name="SiblingBlockSub", description="test")
        master.register_sub_agent(sub)

        context = ExecutionContext(
            call_id=build_call_id("parent_sibling_blocks"),
            stream=True,
            verbose=False,
            conversation_id="conv_sibling_blocks",
            message_id="m1",
            conversation_history=[],
            initial_seq=db_counter["next"],
        )

        executor = ToolExecutor(
            tool_manager=master.tool_manager,
            memory_manager=master.memory_manager,
            agent_name=master.name,
        )
        tool_calls = [
            {
                "id": f"sibling_{i}",
                "type": "function",
                "function": {
                    "name": "SiblingBlockSub",
                    "arguments": json.dumps({"message": f"q{i}", "blocking": blocking}),
                },
            }
            for i in range(sibling_count)
        ]

        async def _record_delegated_query(**kwargs):
            delegated_seq_by_call[kwargs["parent_call_id"]] = kwargs["seq"]

        async def _create_job(**kwargs):
            # Non-blocking dispatch forwards the child initial_seq via job config
            # instead of running the sub in-process; capture it the same way.
            metadata = kwargs["metadata"]
            tool_call_id = kwargs["items"][0]["tool_call_id"]
            child_initial_by_call[tool_call_id] = metadata.config["initial_seq"]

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
                AsyncMock(side_effect=_create_job),
            ),
            patch(
                "framework.services.conversation_service.ConversationService.reserve_conversation_part_seq_block",
                side_effect=_reserve,
            ),
        ):
            async for _ in executor.execute(tool_calls=tool_calls, context=context, content=""):
                pass

        # Pair each dispatch's delegated query seq with its child initial seq.
        for i in range(sibling_count):
            assert f"sibling_{i}" in delegated_seq_by_call
            assert f"sibling_{i}" in child_initial_by_call
        dispatches = sorted(
            (
                (delegated_seq_by_call[f"sibling_{i}"], child_initial_by_call[f"sibling_{i}"])
                for i in range(sibling_count)
            ),
            key=lambda pair: pair[0],
        )

        # Within each dispatch: delegated query sorts before the child's first part.
        for delegated_seq, child_seq in dispatches:
            assert delegated_seq < child_seq

        # Across siblings: each dispatch's whole footprint sits strictly below the
        # next sibling's block start, so ranges are disjoint.
        for (_, child_seq), (next_delegated_seq, _) in zip(dispatches, dispatches[1:], strict=False):
            assert child_seq < next_delegated_seq

        # No two persisted seqs coincide (the (conversation_id, seq) unique index
        # would otherwise fire and re-seq the loser).
        persisted = [seq for pair in dispatches for seq in pair]
        assert len(set(persisted)) == len(persisted)

    @pytest.mark.asyncio
    async def test_process_sub_agent_job_forwards_initial_seq_to_sub_agent_run(self):
        """Batch processor must forward initial_seq into sub_agent.run()."""

        class SeqCapturingBatchSub(SubAgent):
            captured_initial_seq: int | None = None
            captured_persist_trace_phases: bool | None = None
            captured_kwargs: dict[str, object] = {}

            async def _do(self, _input, context, **kwargs):
                SeqCapturingBatchSub.captured_initial_seq = context.initial_seq
                SeqCapturingBatchSub.captured_persist_trace_phases = context.persist_trace_phases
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
            patch(
                "framework.batch.processor.mark_processing",
                new=AsyncMock(side_effect=make_batch_job_ownership),
            ),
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
                depth=1,
                initial_seq=777,
                max_tokens=444,
                top_p=0.9,
                frequency_penalty=0.2,
                presence_penalty=-0.2,
                reasoning={"mode": "effort", "effort": "low"},
                voice="professional",
                style="step-by-step",
                verbosity="high",
                persist_trace_phases=True,
            )

        assert SeqCapturingBatchSub.captured_initial_seq == 777
        assert SeqCapturingBatchSub.captured_persist_trace_phases is True
        assert SeqCapturingBatchSub.captured_kwargs.get("max_tokens") == 444
        assert SeqCapturingBatchSub.captured_kwargs.get("top_p") == 0.9
        assert SeqCapturingBatchSub.captured_kwargs.get("frequency_penalty") == 0.2
        assert SeqCapturingBatchSub.captured_kwargs.get("presence_penalty") == -0.2
        assert SeqCapturingBatchSub.captured_kwargs.get("reasoning") == ReasoningConfig(mode="effort", effort="low")
        assert "reasoning_effort" not in SeqCapturingBatchSub.captured_kwargs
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

    async def _do(self, _input, context, **_kwargs):
        _RecordingSub.received_histories.append(context.conversation_history)
        yield Event.delta(
            call_id=context.call_id,
            content={"final_response": "ok", "tool_calls": []},
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
        )


class TestScopedHistoryCaching:
    """ToolExecutor delegates scoped-history reuse to the shared cache helper."""

    @pytest.fixture(autouse=True)
    def _reserve_child_seq_block(self):
        counter = {"next": 500_000}

        async def _reserve(_conversation_id, block_size=None):
            start = counter["next"]
            counter["next"] += 100_000
            return start

        with patch(
            "framework.services.conversation_service.ConversationService.reserve_conversation_part_seq_block",
            side_effect=_reserve,
        ):
            yield

    @pytest.fixture(autouse=True)
    def _clear_services(self):
        ServiceRegistry.clear()

        class _DummyLLM:
            pass

        ServiceRegistry.register("llm_service", _DummyLLM())
        _RecordingSub.received_histories = []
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

    @staticmethod
    def _prior_history_with_sub_agent_segment(tool_name: str) -> list[dict[str, object]]:
        return _prior_history_with_sub_agent_segment(tool_name)

    @pytest.mark.asyncio
    async def test_same_cutoff_delegations_call_shared_cache_helper(self):
        master = Agent(name="MemoMaster")
        sub = _RecordingSub(name="MemoSub", description="test")
        master.register_sub_agent(sub)

        executor = ToolExecutor(
            tool_manager=master.tool_manager,
            memory_manager=master.memory_manager,
            agent_name=master.name,
        )

        def _scoped_history() -> list[dict[str, object]]:
            return build_sub_agent_scoped_history(
                [
                    _make_part("user", "First question", seq=10, parent_call_id="inv1"),
                    _make_part("agent_text", "First answer", seq=12, parent_call_id="inv1", call_id="inv1"),
                ]
            )

        get_history = AsyncMock(side_effect=lambda **_kwargs: _scoped_history())

        def _fresh_context(seq_start: int) -> ExecutionContext:
            ctx = ExecutionContext(
                call_id=build_call_id("memo_parent"),
                stream=True,
                verbose=False,
                conversation_id="conv_memo",
                message_id="m1",
                conversation_history=self._prior_history_with_sub_agent_segment("MemoSub"),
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
            # both sub-agent dispatches ask the shared cache helper for the same
            # before_seq.
            ctx1 = _fresh_context(100)
            async for _ in executor.execute(tool_calls=self._tool_calls("MemoSub", "c1"), context=ctx1):
                pass

            ctx2 = _fresh_context(100)
            async for _ in executor.execute(tool_calls=self._tool_calls("MemoSub", "c2"), context=ctx2):
                pass

        # ToolExecutor no longer has its own duplicate memo; SharedCache owns
        # reuse inside get_sub_agent_scoped_history_cached.
        assert get_history.await_count == 2
        assert [call.kwargs["before_seq"] for call in get_history.await_args_list] == [100, 100]
        assert len(_RecordingSub.received_histories) == 2
        first, second = _RecordingSub.received_histories
        # Scoped history carries per-message ``_seq``; compare on LLM-facing shape.
        for history in (first, second):
            assert [m["role"] for m in history] == ["user", "assistant"]
            assert _delegated_user_text(history[0]) == "First question"
            assert history[1]["content"] == "First answer"
        # Two separate reads of one snapshot must be byte-identical, anchors included.
        assert strip_seq_keys(first) == strip_seq_keys(second)
        assert [m[SEQ_KEY] for m in first] == [10, 12]
        assert first is not second

    @pytest.mark.asyncio
    async def test_distinct_before_seq_rebuilds_again(self):
        """A different before_seq is a cache miss — correctness over reuse: the
        growing transcript must be re-read and re-parsed for the new cutoff.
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
        get_history = AsyncMock(return_value=build_sub_agent_scoped_history(prior_parts))

        def _ctx(seq_start: int) -> ExecutionContext:
            ctx = ExecutionContext(
                call_id=build_call_id("memo_parent2"),
                stream=True,
                verbose=False,
                conversation_id="conv_memo2",
                message_id="m1",
                conversation_history=self._prior_history_with_sub_agent_segment("MemoSub2"),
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

        # Distinct before_seq -> two helper reads, no stale reuse.
        assert get_history.await_count == 2
        assert [call.kwargs["before_seq"] for call in get_history.await_args_list] == [50, 80]

    @pytest.mark.asyncio
    async def test_out_of_order_concurrent_history_rebuilds_do_not_share_executor_memo(self):
        """Concurrent duplicate sub-agent calls rely on the shared cache helper."""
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
            return build_sub_agent_scoped_history(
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
                conversation_history=self._prior_history_with_sub_agent_segment("MemoSubRace"),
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

        assert sorted(seen_before_seq) == [50, 80]

    @pytest.mark.asyncio
    async def test_successful_empty_history_flows_through_shared_cache_helper(self):
        """An empty scoped history is still a successful shared-cache helper result."""
        master = Agent(name="MemoMasterEmpty")
        sub = _RecordingSub(name="MemoSubEmpty", description="test")
        master.register_sub_agent(sub)

        executor = ToolExecutor(
            tool_manager=master.tool_manager,
            memory_manager=master.memory_manager,
            agent_name=master.name,
        )
        get_history = AsyncMock(return_value=[])

        def _ctx() -> ExecutionContext:
            ctx = ExecutionContext(
                call_id=build_call_id("memo_parent_empty"),
                stream=True,
                verbose=False,
                conversation_id="conv_memo_empty",
                message_id="m1",
                conversation_history=self._prior_history_with_sub_agent_segment("MemoSubEmpty"),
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

        assert get_history.await_count == 2
        assert _RecordingSub.received_histories == [[], []]
        assert [call.kwargs["before_seq"] for call in get_history.await_args_list] == [42, 42]
