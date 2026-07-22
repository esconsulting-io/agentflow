"""Reflection-rejected drafts must not orphan the durable assistant-message row.

``durable_stream`` is on even while reflection may reject (so a crash
mid-draft recovers the partial answer instead of losing it). That means the
buffered first draft already writes a durable ``agent_text`` row before
reflection runs. The draft's client-facing events are buffered and discarded
on rejection — and the durable row it wrote must be soft-replaced too, or the
unfiltered timeline join (``timeline_service`` ``"\n\n".join(p.content ...)``
over *all* turn ``agent_text`` parts) concatenates the rejected draft with the
accepted answer and the user sees a doubled answer.

The fix sets ``replaced_at`` on the rejected draft's row at the shared
reflection-reject cleanup seam, immediately adjacent to S1's artifact
supersede. ``replaced_at`` is the single ``active_parts_filter()`` chokepoint
both the active-view read and the parts-stats read funnel through, so no
timeline / cursor / recovery change is needed.

These tests drive the real agent turn loop (``MockLLMService`` stream,
scripted ``reflect``) so the real reject branch really invokes
``ExecutionService.supersede_assistant_message_state``. The three durable
``ExecutionService`` entry points (``begin`` / ``checkpoint`` / ``supersede``)
are routed through a *stateful* in-memory store so the row the draft writes,
the row the reject path supersedes, and the row the timeline reads back are
the same row. The store's active rows (``replaced_at IS NULL`` — the exact
``active_parts_filter()`` predicate, reproduced not faked) are then fed into
the real ``TimelineBuilder`` to prove the user-visible "no doubled answer"
invariant end to end:

- reject -> the rejected draft's row has ``replaced_at`` set; the active read
  and the real timeline contain ONLY the accepted answer (no doubling)
- accept -> the durable row is finalized ``completed`` (never replaced); path
  unchanged
- crash mid-reflection before the supersede -> the row degrades to the exact
  partial state a non-reflection crash leaves (partial / not replaced) —
  never worse than today's crashed-partial
- multi-reject loop -> every rejected draft's row is superseded; only the
  final accepted answer survives the active read
- cancel mid-draft under ``will_reflect`` -> reflection never runs, the
  supersede seam is never entered, and S1's artifact cleanup is not
  double-handled (no orphan, no regression)
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from framework.agents.agent import Agent
from framework.database.base import ConversationPartData
from framework.execution.runtime_context import RuntimeContext
from framework.models.executable import Event, EventType
from framework.services import ServiceRegistry
from framework.services.execution_contract import TERMINAL_OUTCOME_USER_STOPPED
from framework.services.outbox_handlers import HANDLER_RECORD_AGENT_TEXT_SEGMENT
from framework.services.timeline_service import TimelineBuilder
from framework.utils.datetime_utils import utc_now_naive
from tests.utils.mock_services import MockLLMService

pytestmark = [
    pytest.mark.core,
    pytest.mark.mock_only,
    pytest.mark.streaming,
]

# Drafts are kept above ``REFLECTION_TRIVIAL_DRAFT_MAX_CHARS`` so the
# trivial-turn skip does not fire — these tests exercise the reflect/reject
# durable-row path, which only runs on substantive answers.
_DRAFT_1 = (
    "Draft one: the Q3 figures are $4.1M, sent to boss@example.com for review ahead of the quarterly board meeting."
)
_DRAFT_2 = (
    "Draft two: revised — Q3 figures are $4.2M, sent to cfo@example.com for review ahead of the quarterly meeting."
)
_FINAL = (
    "Final answer: Q3 revenue closed at $4.2M, with the corrected figures circulated to the finance leadership team."
)


class _DurableRowStore:
    """Stateful in-memory stand-in for the durable ``agent_text`` row.

    Backs the three ``ExecutionService`` durable entry points the agent's
    durable-streaming path uses: ``begin_assistant_message_state`` (row
    create), ``checkpoint_assistant_message_state`` (status/content update,
    incl. terminal finalize) and ``supersede_assistant_message_state``
    (``replaced_at`` set on the reflection-reject seam). ``active_rows``
    applies the *real* ``active_parts_filter()`` predicate
    (``replaced_at IS NULL``) — the chokepoint is reproduced, not faked.
    """

    def __init__(self) -> None:
        self.rows: dict[str, ConversationPartData] = {}

    async def begin(
        self,
        *,
        conversation_id: str,
        call_id: str,
        parent_call_id: str | None,
        root_call_id: str | None,
        seq: int,
        part_id: str,
        content: str = "",
        extra_metadata: dict[str, Any] | None = None,  # noqa: ARG002 — not asserted
        started_at: Any = None,  # noqa: ARG002
    ) -> ConversationPartData:
        assert part_id not in self.rows, f"durable row {part_id} created twice"
        row = ConversationPartData(
            id=part_id,
            conversation_id=conversation_id,
            part_type="agent_text",
            seq=seq,
            content=content,
            call_id=call_id,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            started_at=utc_now_naive(),
            status="streaming",
        )
        self.rows[part_id] = row
        return row

    async def checkpoint(
        self,
        *,
        part_id: str,
        content: str,
        stream_state: str = "streaming",
        error_info: dict[str, Any] | None = None,  # noqa: ARG002 — not asserted
        extra_metadata: dict[str, Any] | None = None,
        completed_at: Any = None,  # noqa: ARG002
        reflection_forced_final: bool | None = None,
        reflection_rejected_count: int | None = None,
    ) -> ConversationPartData | None:
        row = self.rows.get(part_id)
        if row is None:
            return None
        update: dict[str, Any] = {"content": content, "status": stream_state}
        if extra_metadata is not None:
            update["extra_metadata"] = {**row.extra_metadata, **extra_metadata}
        if reflection_forced_final is not None:
            update["reflection_forced_final"] = reflection_forced_final
        if reflection_rejected_count is not None:
            update["reflection_rejected_count"] = reflection_rejected_count
        updated = row.model_copy(update=update)
        self.rows[part_id] = updated
        return updated

    async def supersede(
        self,
        part_id: str,
        *,
        reflection_rejection: dict[str, Any] | None = None,
    ) -> ConversationPartData | None:
        # Mirrors ExecutionService.supersede_assistant_message_state ->
        # update_conversation_part(part_id, {"replaced_at": ..., metadata: ...}).
        row = self.rows.get(part_id)
        if row is None:
            return None
        update: dict[str, Any] = {"replaced_at": utc_now_naive()}
        if reflection_rejection is not None:
            update["extra_metadata"] = {**row.extra_metadata, **reflection_rejection}
        updated = row.model_copy(update=update)
        self.rows[part_id] = updated
        return updated

    def all_rows(self) -> list[ConversationPartData]:
        return sorted(self.rows.values(), key=lambda p: (p.seq, p.id))

    def active_rows(self) -> list[ConversationPartData]:
        # The exact predicate active_parts_filter() emits.
        return [p for p in self.all_rows() if p.replaced_at is None]

    def replaced_rows(self) -> list[ConversationPartData]:
        return [p for p in self.all_rows() if p.replaced_at is not None]


class _ReflectionDraftAgent(Agent):
    """Real agent whose ``reflect`` verdict is scripted per turn.

    ``chat`` / ``_process_chat_turn`` are NOT overridden — the real
    durable-streaming path runs against ``MockLLMService`` so the reject
    branch genuinely invokes ``supersede_assistant_message_state``.
    """

    def __init__(
        self,
        reflect_outcomes: list[tuple[bool, str]],
        *,
        llm_service: Any,
        enable_reflection: bool,
    ) -> None:
        super().__init__(
            name="ReflectionDraftAgent",
            enable_reflection=enable_reflection,
            max_turns=6,
            llm_service=llm_service,
        )
        self.config.max_reflection_attempts = max(len(reflect_outcomes), 1)
        self._reflect_outcomes = list(reflect_outcomes)
        self.memory_manager.manage_conversation_history = AsyncMock(side_effect=lambda history, **_kwargs: history)

    async def reflect(
        self,
        response: str,  # noqa: ARG002
        original_query: str,  # noqa: ARG002
        conversation_history: list[dict[str, Any]] | None = None,  # noqa: ARG002
        call_id: str | None = None,
        verbose: bool | None = None,  # noqa: ARG002
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        conversation_id: str | None = None,  # noqa: ARG002
        message_id: str | None = None,  # noqa: ARG002
        model: str | None = None,  # noqa: ARG002
        temperature: float | None = None,  # noqa: ARG002
        request_context: RuntimeContext | None = None,  # noqa: ARG002
        cancellation_token: asyncio.Event | None = None,  # noqa: ARG002
    ) -> AsyncIterator[Event]:
        if not self._reflect_outcomes:
            raise AssertionError("reflect() invoked beyond configured outcomes")
        adequate, critique = self._reflect_outcomes.pop(0)
        reflection_call_id = call_id
        yield Event.start(
            call_id=reflection_call_id,
            name="reflection",
            role="capability",
            input={"response": "stub"},
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            seq=0,
        )
        yield Event.end(
            call_id=reflection_call_id,
            result={"adequate": adequate, "critique": critique},
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            seq=1,
        )


@pytest.fixture
def store(monkeypatch) -> _DurableRowStore:
    """Route durable assistant-row writes through one stateful store."""
    s = _DurableRowStore()

    async def _outboxed_begin(handler_name: str, payload: dict[str, Any]) -> str:
        assert handler_name == HANDLER_RECORD_AGENT_TEXT_SEGMENT
        await s.begin(
            conversation_id=payload["conversation_id"],
            call_id=payload["call_id"],
            parent_call_id=payload.get("parent_call_id"),
            root_call_id=payload.get("root_call_id"),
            seq=payload["seq"],
            part_id=payload["part_id"],
            content=payload["content"],
            extra_metadata=payload.get("extra_metadata"),
            started_at=payload.get("started_at"),
        )
        return "outbox_durable_begin"

    monkeypatch.setattr("framework.agents.agent.enqueue_outbox_and_apply", _outboxed_begin)
    monkeypatch.setattr(
        "framework.agents.agent.ExecutionService.begin_assistant_message_state",
        s.begin,
    )
    monkeypatch.setattr(
        "framework.agents.agent.ExecutionService.checkpoint_assistant_message_state",
        s.checkpoint,
    )
    monkeypatch.setattr(
        "framework.agents.agent.ExecutionService.supersede_assistant_message_state",
        s.supersede,
    )
    return s


@pytest.fixture(autouse=True)
def _reset_services():
    original = ServiceRegistry._services.copy()
    ServiceRegistry._services.clear()
    yield
    ServiceRegistry._services.clear()
    ServiceRegistry._services.update(original)


def _persistence_patches():
    """No-DB stubs for side-channels that are NOT the durable text row."""
    return (
        patch(
            "framework.agents.agent.ExecutionService.record_agent_text_segment",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "framework.agents.agent.ExecutionService.record_agent_reasoning_segment",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "framework.agents.agent.ExecutionService.log_execution_metrics",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "framework.agents.agent.ConversationService.get_pending_injections",
            new=AsyncMock(return_value=[]),
        ),
    )


async def _run(agent: _ReflectionDraftAgent, **extra: Any) -> list[Event]:
    events: list[Event] = []
    p1, p2, p3, p4 = _persistence_patches()
    with p1, p2, p3, p4:
        async for event in agent.run(
            input="summarise Q3 revenue",
            stream=True,
            verbose=True,
            call_id="root_call",
            conversation_id="conv_durable_reflect",
            conversation_history=[],
            history_preloaded=True,
            **extra,
        ):
            events.append(event)
    return events


def _timeline_assistant_texts(store: _DurableRowStore) -> list[str]:
    """Active rows -> real ``TimelineBuilder`` -> assistant message contents.

    The active-view read (``replaced_at IS NULL``) feeding the real builder
    is the same pipeline the timeline endpoint runs; this proves the
    user-visible invariant, not just the DB column.
    """
    messages = TimelineBuilder(store.active_rows(), []).build()
    return [m["content"] for m in messages if m["role"] == "assistant"]


@pytest.mark.asyncio
async def test_rejected_draft_row_superseded_timeline_shows_only_accepted(store):
    """Reject the first draft; the refined second draft is accepted.

    The rejected draft's durable row must have ``replaced_at`` set, the active
    read must contain ONLY the accepted answer, and the real timeline must
    render a single assistant message (no draft+answer doubling).
    """
    agent = _ReflectionDraftAgent(
        reflect_outcomes=[(False, "Wrong recipient and figure — redo"), (True, "")],
        enable_reflection=True,
        llm_service=MockLLMService(responses=[_DRAFT_1, _FINAL]),
    )

    events = await _run(agent)

    replaced = store.replaced_rows()
    active = store.active_rows()

    assert len(replaced) == 1, f"exactly the rejected draft row must be superseded, got {store.all_rows()}"
    assert "Draft one" in (replaced[0].content or ""), "the superseded row must be the rejected draft"

    assert len(active) == 1, f"only the accepted answer must remain active, got {active}"
    assert _FINAL in (active[0].content or "")
    assert "Draft one" not in (active[0].content or "")

    # End-to-end user-visible proof: the real timeline join sees one answer.
    assistant_texts = _timeline_assistant_texts(store)
    assert len(assistant_texts) == 1, f"timeline must show exactly one assistant message, got {assistant_texts}"
    assert _FINAL in assistant_texts[0]
    assert "Draft one" not in assistant_texts[0], "rejected draft must not be concatenated into the timeline answer"

    # The rejected draft never reached the client stream either.
    root_text = "".join(
        e.content
        for e in events
        if e.type == EventType.DELTA and e.call_id == "root_call" and isinstance(e.content, str)
    )
    assert "Draft one" not in root_text
    assert _FINAL in root_text


@pytest.mark.asyncio
async def test_rejected_draft_row_is_self_describing_with_critique(store):
    """The superseded rejected draft must carry the critique that flagged it.

    Recovery via ``include_replaced=True`` reads this exact row; stamping
    ``reflection_rejected``/``reflection_reason``/``reflection_attempt`` on it
    means "which message was flagged inadequate, and why" is answerable from
    the row alone — no join to the separate refinement-event part.
    """
    critique = "Wrong recipient and figure — redo"
    agent = _ReflectionDraftAgent(
        reflect_outcomes=[(False, critique), (True, "")],
        enable_reflection=True,
        llm_service=MockLLMService(responses=[_DRAFT_1, _FINAL]),
    )

    await _run(agent)

    replaced = store.replaced_rows()
    assert len(replaced) == 1
    rejected = replaced[0]
    assert "Draft one" in (rejected.content or "")
    assert rejected.extra_metadata.get("reflection_rejected") is True
    assert rejected.extra_metadata.get("reflection_reason") == critique
    assert rejected.extra_metadata.get("reflection_attempt") == 1


@pytest.mark.asyncio
async def test_refinement_event_persist_failure_surfaces_on_final_metadata(store):
    """A dropped per-attempt refinement-event row must be visible, not silent.

    ``_record_refinement_event_safe`` persists the refinement-event part via
    ``record_agent_text_segment`` (empty content). When that write fails the
    agent must flag ``run_state`` so the accepted final answer's durable row
    carries ``reflection_event_persist_failed`` in ``extra_metadata`` — the
    final-part ``reflection_history`` stays authoritative while the persistence
    gap is surfaced instead of swallowed.
    """

    async def _fail_on_refinement_event(*_a: Any, content: str = "", **_k: Any) -> None:
        # Only the refinement-event write uses empty content; fail exactly it.
        if content == "":
            raise RuntimeError("refinement-event row write failed")
        return None

    agent = _ReflectionDraftAgent(
        reflect_outcomes=[(False, "redo"), (True, "")],
        enable_reflection=True,
        llm_service=MockLLMService(responses=[_DRAFT_1, _FINAL]),
    )

    events: list[Event] = []
    p1, p2, p3, p4 = _persistence_patches()
    with (
        patch(
            "framework.agents.agent.ExecutionService.record_agent_text_segment",
            new=AsyncMock(side_effect=_fail_on_refinement_event),
        ),
        p2,
        p3,
        p4,
    ):
        async for event in agent.run(
            input="summarise Q3 revenue",
            stream=True,
            verbose=True,
            call_id="root_call",
            conversation_id="conv_durable_reflect",
            conversation_history=[],
            history_preloaded=True,
        ):
            events.append(event)

    active = store.active_rows()
    assert len(active) == 1, f"only the accepted answer survives, got {active}"
    assert active[0].extra_metadata.get("reflection_event_persist_failed") is True


@pytest.mark.asyncio
async def test_forced_final_inadequate_answer_is_queryable_on_columns(store):
    """Force-shipped-inadequate answer: the accepted/forced-final row carries
    the queryable ``reflection_forced_final``/``reflection_rejected_count``
    columns so the flagged-but-shipped set is a cheap column lookup, not a JSON
    scan.

    Every attempt rejects, exhausting ``max_reflection_attempts``; the last
    draft ships anyway (forced final). The durable row must record
    ``reflection_forced_final=True`` and ``reflection_rejected_count`` equal to
    the number of rejecting attempts.
    """
    agent = _ReflectionDraftAgent(
        reflect_outcomes=[(False, "redo 1"), (False, "redo 2")],
        enable_reflection=True,
        llm_service=MockLLMService(responses=[_DRAFT_1, _DRAFT_2]),
    )
    # Cap attempts at 2 so the second rejection forces the final answer out.
    agent.config.max_reflection_attempts = 2

    await _run(agent)

    active = store.active_rows()
    assert len(active) == 1, f"only the forced-final answer survives active, got {active}"
    shipped = active[0]
    assert shipped.reflection_forced_final is True, "force-shipped-inadequate answer must be column-flagged"
    assert shipped.reflection_rejected_count == 2, (
        f"every rejecting attempt must be counted, got {shipped.reflection_rejected_count}"
    )


@pytest.mark.asyncio
async def test_accepted_first_draft_row_finalized_not_replaced(store):
    """Reflection accepts the first draft -> its durable row is finalized
    ``completed`` and is NEVER superseded. Accept path unchanged.
    """
    agent = _ReflectionDraftAgent(
        reflect_outcomes=[(True, "")],
        enable_reflection=True,
        llm_service=MockLLMService(responses=[_DRAFT_1]),
    )

    await _run(agent)

    rows = store.all_rows()
    assert len(rows) == 1, f"accept path must leave exactly one durable row, got {rows}"
    row = rows[0]
    assert row.replaced_at is None, "accepted answer's row must not be soft-replaced"
    assert row.status == "completed", f"accepted answer's row must be finalized completed, got {row.status}"
    assert _DRAFT_1 in (row.content or "")

    assistant_texts = _timeline_assistant_texts(store)
    assert len(assistant_texts) == 1
    assert _DRAFT_1 in assistant_texts[0]


@pytest.mark.asyncio
async def test_crash_mid_reflection_before_supersede_degrades_to_normal_partial(store):
    """A crash AFTER the draft row is written but BEFORE the reject supersede
    must leave the row in the exact state a non-reflection crash leaves —
    never worse.

    ``reflect`` raises mid-reflection. The reject branch (and its supersede)
    is therefore never reached. ``run()`` surfaces the failure and the durable
    finalizer writes the partial row terminal exactly as it would for a crash
    on a non-reflected turn: present, not replaced, flagged partial. This PR
    adds no new failure mode here.
    """

    class _CrashingReflectAgent(_ReflectionDraftAgent):
        async def reflect(self, *_a: Any, **_k: Any) -> AsyncIterator[Event]:
            raise RuntimeError("reflection model exploded mid-round-trip")
            yield  # pragma: no cover — generator marker

    agent = _CrashingReflectAgent(
        reflect_outcomes=[(False, "unused")],
        enable_reflection=True,
        llm_service=MockLLMService(responses=[_DRAFT_1]),
    )

    events = await _run(agent)

    assert any(e.type == EventType.ERROR for e in events), "the mid-reflection crash must surface as a terminal error"

    rows = store.all_rows()
    assert len(rows) == 1, f"the draft row must still exist after a mid-reflection crash, got {rows}"
    row = rows[0]
    # Degrades to the SAME shape as a non-reflection crashed partial: the row
    # survives (crash recovery can show the partial) and is NOT replaced —
    # the supersede path was never entered, so this is not worse than today.
    assert row.replaced_at is None, "a crash before the reject branch must not soft-replace the row"
    assert row.status in {"streaming", "cancelled_partial", "failed_partial", "completed"}, (
        f"crashed draft must hold a normal partial/terminal status, got {row.status}"
    )
    assert "Draft one" in (row.content or "")


@pytest.mark.asyncio
async def test_multi_reject_loop_supersedes_every_rejected_row(store):
    """Two consecutive rejections then accept: every rejected draft's durable
    row is superseded and only the final accepted answer survives the active
    read and the timeline.
    """
    agent = _ReflectionDraftAgent(
        reflect_outcomes=[(False, "redo 1"), (False, "redo 2"), (True, "")],
        enable_reflection=True,
        llm_service=MockLLMService(responses=[_DRAFT_1, _DRAFT_2, _FINAL]),
    )

    await _run(agent)

    replaced = sorted(store.replaced_rows(), key=lambda p: p.seq)
    active = store.active_rows()

    assert len(replaced) == 2, f"both rejected drafts must be superseded, got {store.all_rows()}"
    assert "Draft one" in (replaced[0].content or "")
    assert "Draft two" in (replaced[1].content or "")

    assert len(active) == 1, f"only the final accepted answer survives, got {active}"
    assert _FINAL in (active[0].content or "")

    assistant_texts = _timeline_assistant_texts(store)
    assert len(assistant_texts) == 1, f"timeline must show one answer after a multi-reject loop, got {assistant_texts}"
    assert _FINAL in assistant_texts[0]
    assert "Draft one" not in assistant_texts[0]
    assert "Draft two" not in assistant_texts[0]


@pytest.mark.asyncio
async def test_cancel_mid_draft_under_reflection_never_enters_supersede_seam(store):
    """Cancel mid-draft under ``will_reflect``: reflection never runs, so the
    shared reject-cleanup seam (Option B's durable supersede AND S1's artifact
    supersede) is never entered.

    The draft is interrupted before it completes, so ``reflect`` is not
    consumed and ``reflection_request`` is never ``"refine"``. The durable row
    is finalized by the normal cancel path (a partial status), not
    soft-replaced — Option B introduces no new behaviour and does not
    double-handle S1's artifact cleanup on the cancel path.
    """
    cancel_token = asyncio.Event()

    class _CancelMidDraftLLM(MockLLMService):
        async def create_stream(self, *_a: Any, **_k: Any):
            for piece in ("Draft one: the Q3 ", "figures are $4.1M, ", "sent to boss"):
                yield SimpleNamespace(
                    choices=[SimpleNamespace(delta=SimpleNamespace(content=piece), finish_reason=None)]
                )
            cancel_token.set()
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content="@example.com."), finish_reason=None)]
            )
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(), finish_reason="stop")])

    agent = _ReflectionDraftAgent(
        reflect_outcomes=[(True, "")],
        enable_reflection=True,
        llm_service=_CancelMidDraftLLM(responses=["unused"]),
    )

    events = await _run(agent, cancellation_token=cancel_token)

    assert any(
        e.type == EventType.END
        and isinstance(e.content, dict)
        and e.content.get("result", {}).get("terminal_outcome") == TERMINAL_OUTCOME_USER_STOPPED
        for e in events
    ), "cancellation must surface as a terminal cancelled end event"

    # Reflection never ran: the reject-cleanup seam (and both supersede calls)
    # was never entered, so there is no double-handling with S1's artifact
    # cleanup and no new orphan.
    assert agent._reflect_outcomes == [(True, "")], "reflect() must not be consumed — cancel precedes reflection"

    rows = store.all_rows()
    assert len(rows) == 1, f"cancel mid-draft must leave exactly the one partial row, got {rows}"
    row = rows[0]
    assert row.replaced_at is None, (
        "cancel-mid-draft must NOT soft-replace the row (the reject seam was never entered); "
        f"got replaced_at={row.replaced_at}"
    )
    assert row.status in {"cancelled_partial", "streaming"}, (
        f"interrupted draft must be finalized by the normal cancel path, got {row.status}"
    )
