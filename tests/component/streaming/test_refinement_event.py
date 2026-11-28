"""
Tests for the ``refinement`` SSE event emitted when the reflection
layer rejects a buffered preamble.

When reflection fails the LLM's first draft, the buffered
delta text is discarded and the agent makes another turn to produce a
refined response. During that pause the client sees nothing, which users
read as a hang. The backend emits a single ``refinement`` event
between the last (discarded) preamble chunk and the first refined chunk
so the UI can show a "Refining response..." hint.

The negative case also matters: when reflection passes the preamble, the
event must NOT fire, otherwise the hint would flash on every turn.
"""

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, Literal
from unittest.mock import AsyncMock, patch

import pytest

from framework.agents._models import (
    ChatTurnPayload,
    ChatTurnResult,
    LLMCallOverrides,
    RuntimeContextInvariants,
    TurnState,
    _RunState,
)
from framework.agents.agent import Agent
from framework.execution.runtime_context import RuntimeContext
from framework.models.executable import Event, EventMetadata, EventType, ExecutionContext
from framework.services import ServiceRegistry
from tests.fixtures.nonpersistent_agent import (
    no_prompt_block_sources,  # noqa: F401
    nonpersistent_agent_admission,
)
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy

pytestmark = [
    pytest.mark.usefixtures("no_prompt_block_sources"),
    pytest.mark.core,
    pytest.mark.mock_only,
    pytest.mark.streaming,
]


@pytest.fixture(autouse=True)
def _tenant_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(
        monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4", "openai/gpt-5.4-mini"}), tenant_id="tenant-a"
    )


# Distinct drafts make the reflection and retry sequence easy to assert.
_FIRST_DRAFT = "First draft — likely rejected. This is a substantive multi-sentence answer that the judge will assess."
_REFINED_DRAFT = (
    "Refined draft — should be kept. This is the substantive corrected answer after the judge rejected the draft."
)
_THIRD_DRAFT = (
    "Third draft — shouldn't be reached. This substantive answer is here only as an unused third reflection turn."
)


class _ReflectionAgent(Agent):
    """Minimal agent that returns a content-only stream on each turn.

    ``_reflect_outcomes`` is a list of ``(outcome, critique)``
    tuples consumed by the stubbed ``reflect`` method, one per turn. The
    ``chat`` method returns distinct text on each turn so tests can assert
    which delta is preamble (discarded) and which is the refined reply
    (kept).
    """

    def __init__(self, reflect_outcomes: list[tuple[Literal["passed", "failed"], str]]):
        super().__init__(
            name="ReflectionAgent",
            enable_reflection=True,
            max_turns=5,
            llm_config={"model": "openai/gpt-5.4"},
        )
        # Framework allows up to 3 reflection attempts by default; bump to
        # the outcome list length so the test controls every attempt.
        self.config.max_reflection_attempts = max(len(reflect_outcomes), 1)
        self._reflect_outcomes = list(reflect_outcomes)
        self._chat_turn = 0
        # Per-turn text for the preamble / refined draft. Distinct strings keep
        # assertions unambiguous.
        self._turn_text = [_FIRST_DRAFT, _REFINED_DRAFT, _THIRD_DRAFT]

    async def chat(self, messages, context, **_kwargs):  # noqa: ARG002
        self._chat_turn += 1
        text = self._turn_text[min(self._chat_turn - 1, len(self._turn_text) - 1)]
        yield (
            Event.delta(
                call_id=context.call_id,
                content=text,
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
                metadata=context.metadata,
                seq=context.next_seq(),
            ),
            None,
        )
        yield (
            None,
            ChatTurnPayload(
                final_response=text,
                tool_calls=[],
                reasoning_summary=None,
                thinking_blocks=None,
                reasoning_items=None,
            ),
        )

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
        request_context: RuntimeContext | None = None,  # noqa: ARG002
        cancellation_token: asyncio.Event | None = None,  # noqa: ARG002
    ) -> AsyncIterator[Event]:
        if not self._reflect_outcomes:
            raise AssertionError("reflect() invoked beyond configured outcomes")
        outcome, critique = self._reflect_outcomes.pop(0)
        # The agent generates the capability call_id and threads it in via
        # ``call_id``; the real executable emits START/END under that id, and
        # the agent loop binds the END result on ``event.call_id == call_id``.
        # Honor it so the stub mirrors that contract.
        reflection_call_id = call_id
        # Parent of the reflection span is the agent turn's call_id (passed
        # in as ``parent_call_id`` from _do). Preserve that so the agent
        # loop correlates the START/END pair.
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
            result={"outcome": outcome, "critique": critique},
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            seq=1,
        )


class _SlowDraftReflectionAgent(_ReflectionAgent):
    async def chat(self, messages, context, **_kwargs):  # noqa: ARG002
        self._chat_turn += 1
        text = self._turn_text[min(self._chat_turn - 1, len(self._turn_text) - 1)]
        yield (
            Event.delta(
                call_id=context.call_id,
                content=text[:20],
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
                metadata=context.metadata,
                seq=context.next_seq(),
            ),
            None,
        )
        await asyncio.sleep(0.1)
        yield (
            Event.delta(
                call_id=context.call_id,
                content=text[20:],
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
                metadata=context.metadata,
                seq=context.next_seq(),
            ),
            None,
        )
        yield (
            None,
            ChatTurnPayload(
                final_response=text,
                tool_calls=[],
                reasoning_summary=None,
                thinking_blocks=None,
                reasoning_items=None,
            ),
        )


def _reject_refinement_events(events: list[Event]) -> list[Event]:
    """REFINEMENT events that signal a rejected draft.

    The reflection layer emits two REFINEMENT-typed signals on a turn: a
    transient ``reflection_verifying`` status before the round-trip, and
    the reject event (``reflection_outcome: "failed"``) after a rejection.
    These assertions concern the reject event only.
    """
    return [
        e
        for e in events
        if e.type == EventType.REFINEMENT
        and isinstance(e.content, dict)
        and e.content.get("reflection_outcome") == "failed"
    ]


@pytest.fixture(autouse=True)
def _reset_services(monkeypatch):
    ServiceRegistry.clear()

    class _DummyLLMService:
        pass

    ServiceRegistry.register("llm_service", _DummyLLMService())
    monkeypatch.setattr(
        "framework.agents.agent.enqueue_outbox_and_apply",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "framework.agents.agent.ExecutionService.begin_assistant_message_state",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "framework.agents.agent.ExecutionService.checkpoint_assistant_message_state",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "framework.agents.agent.ConversationService.get_pending_injections",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        "framework.agents.agent.ConversationService.get_last_response_id",
        AsyncMock(return_value=None),
    )
    yield
    ServiceRegistry.clear()


@pytest.mark.asyncio
async def test_refinement_event_emitted_when_preamble_rejected():
    """When reflection rejects the first draft, a single refinement
    event must appear between the discarded preamble and the refined draft.
    """
    agent = _ReflectionAgent(
        reflect_outcomes=[
            ("failed", "First draft missed the user's actual question"),
            ("passed", ""),
        ]
    )

    events: list[Event] = []
    with (
        patch(
            "framework.agents.agent.ExecutionService.record_agent_text_segment",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "framework.agents.agent.ExecutionService.log_execution_metrics",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        async for event in agent.run(
            input="explain reflection",
            stream=True,
            verbose=True,
            call_id="root_call",
            conversation_history=[],
        ):
            events.append(event)

    refining_events = _reject_refinement_events(events)
    assert len(refining_events) == 1, (
        f"Expected exactly one refinement event, got {len(refining_events)} "
        f"(full types: {[e.type.value for e in events]})"
    )
    refining_event = refining_events[0]

    # Event must be attributed to the agent's own call — not nested under
    # reflection — so frontends can bind the hint to the active turn.
    assert refining_event.call_id == "root_call"
    assert refining_event.parent_call_id is None
    assert refining_event.root_call_id == "root_call"
    assert refining_event.seq is not None

    # The refined draft (from turn 2) must be visible to the client; the
    # rejected preamble (from turn 1) must NOT have been yielded as a
    # root-level delta.
    root_deltas = [
        e for e in events if e.type == EventType.DELTA and e.call_id == "root_call" and isinstance(e.content, str)
    ]
    delta_contents = [e.content for e in root_deltas]
    assert _REFINED_DRAFT in delta_contents
    assert _FIRST_DRAFT not in delta_contents, "Rejected preamble must never be yielded to the client stream"

    # Ordering: the refining event must appear strictly before the first
    # refined delta so the UI hint renders during the pause rather than
    # after the refined text has started streaming.
    refining_idx = events.index(refining_event)
    refined_delta_idx = next(
        i
        for i, e in enumerate(events)
        if e.type == EventType.DELTA and e.call_id == "root_call" and e.content == _REFINED_DRAFT
    )
    assert refining_idx < refined_delta_idx, "refinement must be emitted before the refined response starts"


def _drafting_status_events(events: list[Event]) -> list[Event]:
    return [
        e
        for e in events
        if e.type == EventType.REFINEMENT
        and isinstance(e.content, dict)
        and e.content.get("reflection_drafting") is True
    ]


@pytest.mark.asyncio
async def test_drafting_status_repeats_while_reflection_buffers_draft(monkeypatch):
    """Reflection buffers answer deltas, but it must not make the live stream
    look hung while a long draft is still being produced.
    """
    monkeypatch.setattr("framework.agents.agent._REFLECTION_PROGRESS_STATUS_INTERVAL_SECONDS", 0.02)
    agent = _SlowDraftReflectionAgent(reflect_outcomes=[("passed", "")])

    events: list[Event] = []
    with (
        patch(
            "framework.agents.agent.ExecutionService.record_agent_text_segment",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "framework.agents.agent.ExecutionService.log_execution_metrics",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        async for event in agent.run(
            input="explain reflection",
            stream=True,
            verbose=True,
            call_id="root_call",
            conversation_history=[],
        ):
            events.append(event)

    drafting_events = _drafting_status_events(events)
    assert len(drafting_events) >= 2
    assert drafting_events[0].content == {
        "reflection_drafting": True,
        "reflection_attempt": 1,
        "reflection_max_attempts": 1,
    }

    first_drafting_idx = events.index(drafting_events[0])
    first_visible_draft_idx = next(
        i for i, e in enumerate(events) if e.type == EventType.DELTA and e.call_id == "root_call"
    )
    assert first_drafting_idx < first_visible_draft_idx


@pytest.mark.asyncio
async def test_drafting_status_resumes_after_reflection_rejects_regeneration(monkeypatch):
    monkeypatch.setattr("framework.agents.agent._REFLECTION_PROGRESS_STATUS_INTERVAL_SECONDS", 0.02)
    agent = _SlowDraftReflectionAgent(
        reflect_outcomes=[
            ("failed", "first draft missed the point"),
            ("passed", ""),
        ]
    )

    events: list[Event] = []
    with (
        patch(
            "framework.agents.agent.ExecutionService.record_agent_text_segment",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "framework.agents.agent.ExecutionService.log_execution_metrics",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        async for event in agent.run(
            input="explain reflection",
            stream=True,
            verbose=True,
            call_id="root_call",
            conversation_history=[],
        ):
            events.append(event)

    reject_event = _reject_refinement_events(events)[0]
    reject_idx = events.index(reject_event)
    drafting_after_reject = [e for e in _drafting_status_events(events) if events.index(e) > reject_idx]
    assert drafting_after_reject, "regeneration after a rejected draft must not be silent"

    first_refined_delta_idx = next(
        i
        for i, e in enumerate(events)
        if e.type == EventType.DELTA and e.call_id == "root_call" and e.content == _REFINED_DRAFT[:20]
    )
    assert events.index(drafting_after_reject[0]) < first_refined_delta_idx


@pytest.mark.asyncio
async def test_verifying_status_streams_before_reflection_round_trip():
    """A reflection-enabled turn must stream a "verifying" status event
    before the reflection LLM round-trip — not withhold ALL output until
    reflection clears (which the user reads as a frozen UI for
    ``T(answer) + T(reflection)``).

    The status must precede reflection's START event and must arrive
    before any first-draft text reaches the client (the draft is buffered
    until approval), and the reflection outcome must still be applied:
    the rejected draft is discarded and the refined draft is kept.
    """
    agent = _ReflectionAgent(
        reflect_outcomes=[
            ("failed", "first draft missed the point"),
            ("passed", ""),
        ]
    )

    events: list[Event] = []
    with (
        nonpersistent_agent_admission(),
        patch(
            "framework.agents.agent.ExecutionService.record_agent_text_segment",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "framework.agents.agent.ExecutionService.log_execution_metrics",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        async for event in agent.run(
            input="explain reflection",
            stream=True,
            verbose=True,
            call_id="root_call",
            conversation_id="conv_verify",
            conversation_history=[],
            history_preloaded=True,
        ):
            events.append(event)

    # The verifying marker is a REFINEMENT-typed event whose content flags
    # ``reflection_verifying`` — distinct from the reject event (which
    # carries ``reflection_outcome: "failed"``).
    verifying_events = [
        e
        for e in events
        if e.type == EventType.REFINEMENT
        and isinstance(e.content, dict)
        and e.content.get("reflection_verifying") is True
    ]
    # One per reflection attempt: the rejected first attempt and the
    # accepted second attempt.
    assert len(verifying_events) == 2, (
        f"Expected one verifying status per reflection attempt, got "
        f"{len(verifying_events)} (types: {[e.type.value for e in events]})"
    )

    first_verifying = verifying_events[0]
    assert first_verifying.call_id == "root_call"
    assert first_verifying.parent_call_id is None
    assert first_verifying.root_call_id == "root_call"
    assert first_verifying.seq is not None
    assert first_verifying.metadata is not None
    assert first_verifying.metadata.show_in_timeline is False
    assert first_verifying.content == {
        "reflection_verifying": True,
        "reflection_attempt": 1,
        "reflection_max_attempts": 2,
        "conversation_id": "conv_verify",
    }

    # The verifying status must arrive before reflection's START event
    # (the round-trip the user would otherwise wait on with no feedback).
    first_verifying_idx = events.index(first_verifying)
    first_reflection_start_idx = next(
        i
        for i, e in enumerate(events)
        if e.type == EventType.START and isinstance(e.content, dict) and e.content.get("name") == "reflection"
    )
    assert first_verifying_idx < first_reflection_start_idx, (
        "verifying status must precede the reflection round-trip so the UI is live, not frozen"
    )

    # No first-draft text leaked to the client before the verifying status
    # (the draft is buffered until reflection approves it) — i.e. the
    # status is the first thing the user sees for this turn, not dead air.
    root_deltas_before_status = [
        e
        for e in events[:first_verifying_idx]
        if e.type == EventType.DELTA and e.call_id == "root_call" and isinstance(e.content, str)
    ]
    assert root_deltas_before_status == [], "first-draft text must not reach the client before the verifying status"

    # Reflection outcome is still applied: rejected draft discarded,
    # refined draft kept.
    root_delta_contents = [
        e.content
        for e in events
        if e.type == EventType.DELTA and e.call_id == "root_call" and isinstance(e.content, str)
    ]
    assert _REFINED_DRAFT in root_delta_contents
    assert _FIRST_DRAFT not in root_delta_contents

    # The refinement (reject) event is unchanged and still fires once.
    reject_events = [
        e
        for e in events
        if e.type == EventType.REFINEMENT
        and isinstance(e.content, dict)
        and e.content.get("reflection_outcome") == "failed"
    ]
    assert len(reject_events) == 1


@pytest.mark.asyncio
async def test_verifying_status_streams_even_when_reflection_approves():
    """The verifying status fires before reflection regardless of outcome
    — including when reflection approves on the first attempt. Otherwise
    the single-attempt happy path (the common case) still shows dead air
    for the whole reflection round-trip.
    """
    agent = _ReflectionAgent(reflect_outcomes=[("passed", "")])

    events: list[Event] = []
    with (
        patch(
            "framework.agents.agent.ExecutionService.record_agent_text_segment",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "framework.agents.agent.ExecutionService.log_execution_metrics",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        async for event in agent.run(
            input="explain reflection",
            stream=True,
            verbose=True,
            call_id="root_call",
            conversation_history=[],
        ):
            events.append(event)

    verifying_events = [
        e
        for e in events
        if e.type == EventType.REFINEMENT
        and isinstance(e.content, dict)
        and e.content.get("reflection_verifying") is True
    ]
    assert len(verifying_events) == 1

    # conversation_id omitted from the run → key absent (frontend treats
    # key-absence as "no conversation"; a stray null would break that).
    assert verifying_events[0].content == {
        "reflection_verifying": True,
        "reflection_attempt": 1,
        "reflection_max_attempts": 1,
    }

    verifying_idx = events.index(verifying_events[0])
    reflection_start_idx = next(
        i
        for i, e in enumerate(events)
        if e.type == EventType.START and isinstance(e.content, dict) and e.content.get("name") == "reflection"
    )
    assert verifying_idx < reflection_start_idx

    # Reflection approved → the (only) draft is released to the client and
    # no reject event fires.
    root_delta_contents = [
        e.content
        for e in events
        if e.type == EventType.DELTA and e.call_id == "root_call" and isinstance(e.content, str)
    ]
    assert _FIRST_DRAFT in root_delta_contents
    assert [
        e
        for e in events
        if e.type == EventType.REFINEMENT
        and isinstance(e.content, dict)
        and e.content.get("reflection_outcome") == "failed"
    ] == []


@pytest.mark.asyncio
async def test_verifying_status_absent_when_reflection_disabled():
    """No reflection round-trip means no verifying status — guards against
    the marker leaking onto turns that never buffer or reflect.
    """

    class _NoReflectAgent(Agent):
        def __init__(self):
            super().__init__(
                name="NoReflectAgent", enable_reflection=False, max_turns=2, llm_config={"model": "openai/gpt-5.4"}
            )

        async def chat(self, messages, context, **_kwargs):  # noqa: ARG002
            yield (
                Event.delta(
                    call_id=context.call_id,
                    content="Only draft — no reflection.",
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id,
                    metadata=context.metadata,
                    seq=context.next_seq(),
                ),
                None,
            )
            yield (
                None,
                ChatTurnPayload(
                    final_response="Only draft — no reflection.",
                    tool_calls=[],
                    reasoning_summary=None,
                    thinking_blocks=None,
                    reasoning_items=None,
                ),
            )

    agent = _NoReflectAgent()
    events: list[Event] = []
    with (
        patch(
            "framework.agents.agent.ExecutionService.record_agent_text_segment",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "framework.agents.agent.ExecutionService.log_execution_metrics",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        async for event in agent.run(
            input="hi",
            stream=True,
            verbose=True,
            call_id="root_call",
            conversation_history=[],
        ):
            events.append(event)

    assert [
        e
        for e in events
        if e.type == EventType.REFINEMENT and isinstance(e.content, dict) and e.content.get("reflection_verifying")
    ] == []


@pytest.mark.asyncio
async def test_refinement_event_not_emitted_when_preamble_accepted():
    """When reflection accepts the first draft, no rejection/refinement
    event is emitted. The stream may still include a transient verifying
    marker before reflection starts.
    """
    agent = _ReflectionAgent(reflect_outcomes=[("passed", "")])

    events: list[Event] = []
    with (
        patch(
            "framework.agents.agent.ExecutionService.record_agent_text_segment",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "framework.agents.agent.ExecutionService.log_execution_metrics",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        async for event in agent.run(
            input="explain reflection",
            stream=True,
            verbose=True,
            call_id="root_call",
            conversation_history=[],
        ):
            events.append(event)

    refining_events = _reject_refinement_events(events)
    assert refining_events == [], (
        f"Expected zero rejection refinement events on accepted reflection, got {len(refining_events)} "
        f"(full types: {[e.type.value for e in events]})"
    )

    # Sanity check: the preamble should now be visible to the client since
    # reflection accepted it.
    root_deltas = [
        e for e in events if e.type == EventType.DELTA and e.call_id == "root_call" and isinstance(e.content, str)
    ]
    delta_contents = [e.content for e in root_deltas]
    assert _FIRST_DRAFT in delta_contents


@pytest.mark.asyncio
async def test_verifying_status_not_collected_for_non_stream_runs():
    agent = _ReflectionAgent(reflect_outcomes=[("passed", "")])

    events: list[Event] = []
    with (
        patch(
            "framework.agents.agent.ExecutionService.record_agent_text_segment",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "framework.agents.agent.ExecutionService.log_execution_metrics",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        async for event in agent.run(
            input="explain reflection",
            stream=False,
            verbose=True,
            call_id="root_call",
            conversation_history=[],
        ):
            events.append(event)

    assert [
        e
        for e in events
        if e.type == EventType.REFINEMENT
        and isinstance(e.content, dict)
        and e.content.get("reflection_verifying") is True
    ] == []


@pytest.mark.asyncio
async def test_refinement_event_payload_shape():
    """The event payload carries enough reflection metadata for live UI state.

    Include ``conversation_id`` when available so the frontend can scope the
    hint to the right conversation even before the next delta arrives. The
    same reflection/refinement metadata is persisted to conversation_parts so
    timeline replay can reconstruct the attempt history.
    """
    agent = _ReflectionAgent(
        reflect_outcomes=[
            ("failed", "needs revision"),
            ("passed", ""),
        ]
    )

    # Faithful recorder for the three durable entry points: the agent
    # generates its own ``part_id`` and passes it to ``begin``, so the
    # recorder keys on that id to track which row the reject path supersedes
    # vs. which the accept path finalizes.
    durable_rows: dict[str, dict[str, Any]] = {}

    async def _begin(*, part_id: str, content: str = "", **_k: Any) -> SimpleNamespace:
        durable_rows[part_id] = {"content": content, "stream_state": "streaming", "replaced": False}
        return SimpleNamespace(id=part_id)

    async def _checkpoint(
        *, part_id: str, content: str, stream_state: str = "streaming", extra_metadata: Any = None, **_k: Any
    ) -> SimpleNamespace:
        row = durable_rows[part_id]
        row.update({"content": content, "stream_state": stream_state, "extra_metadata": extra_metadata})
        return SimpleNamespace(id=part_id)

    async def _supersede(part_id: str, *, reflection_rejection: dict[str, Any] | None = None) -> SimpleNamespace:
        durable_rows[part_id]["replaced"] = True
        if reflection_rejection is not None:
            durable_rows[part_id]["reflection_rejection"] = reflection_rejection
        return SimpleNamespace(id=part_id)

    async def _enqueue_begin(_handler: str, payload: dict[str, Any]) -> None:
        await _begin(
            part_id=payload["part_id"],
            content=payload.get("content", ""),
        )

    events: list[Event] = []
    with (
        nonpersistent_agent_admission(),
        patch(
            "framework.agents.agent.ExecutionService.record_agent_text_segment",
            new_callable=AsyncMock,
            return_value=None,
        ) as record_agent_text_segment,
        patch("framework.agents.agent.enqueue_outbox_and_apply", new=_enqueue_begin),
        patch("framework.agents.agent.ExecutionService.begin_assistant_message_state", new=_begin),
        patch("framework.agents.agent.ExecutionService.checkpoint_assistant_message_state", new=_checkpoint),
        patch("framework.agents.agent.ExecutionService.supersede_assistant_message_state", new=_supersede),
        patch(
            "framework.agents.agent.ExecutionService.log_execution_metrics",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        async for event in agent.run(
            input="explain reflection",
            stream=True,
            verbose=True,
            call_id="root_call",
            conversation_id="conv_test_refining",
            conversation_history=[],
            history_preloaded=True,
        ):
            events.append(event)

    refining_event = _reject_refinement_events(events)[0]

    assert isinstance(refining_event.content, dict)
    assert refining_event.content == {
        "conversation_id": "conv_test_refining",
        "reflection_attempt": 1,
        "reflection_max_attempts": 2,
        "reflection_outcome": "failed",
        "reflection_reason": "needs revision",
    }

    # Metadata is hidden from the timeline — this is a UX hint, not an
    # auditable visible step.
    assert isinstance(refining_event.metadata, EventMetadata)
    assert refining_event.metadata.show_in_timeline is False

    persisted_calls = [call.kwargs for call in record_agent_text_segment.await_args_list]
    refinement_part = next(call for call in persisted_calls if call["content"] == "")
    assert refinement_part["seq"] == refining_event.seq
    assert refinement_part["extra_metadata"] == {
        "content_type": "json",
        "event_type": "refinement",
        "show_in_timeline": False,
        "reflection_attempt": 1,
        "reflection_max_attempts": 2,
        "reflection_outcome": "failed",
        "reflection_reason": "needs revision",
    }

    # The refinement-event part is the ONLY ``record_agent_text_segment``
    # write under reflection: durable streaming stays on across the reject,
    # so both the rejected draft and the accepted answer ride durable rows —
    # neither falls through to the segment writer.
    assert all(call["content"] == "" for call in persisted_calls), (
        f"only the refinement-event part may use record_agent_text_segment, got {persisted_calls}"
    )

    # Two turns under reflection -> two durable rows: the rejected draft and
    # the accepted refinement. Exactly the rejected draft's row is superseded
    # (``replaced_at`` set at the shared reject-cleanup seam); the accepted
    # answer's row is finalized ``completed`` and never replaced.
    assert len(durable_rows) == 2, f"reject+accept must create two durable rows, got {durable_rows}"
    replaced = [r for r in durable_rows.values() if r["replaced"]]
    kept = [r for r in durable_rows.values() if not r["replaced"]]
    assert len(replaced) == 1 and replaced[0]["content"] == _FIRST_DRAFT, (
        f"only the rejected draft's durable row may be superseded, got {durable_rows}"
    )
    assert len(kept) == 1
    final_row = kept[0]
    assert final_row["stream_state"] == "completed"
    assert final_row["content"] == _REFINED_DRAFT

    # The full reflection-attempt history rides the accepted row's terminal
    # checkpoint ``extra_metadata`` (the single source of truth now that the
    # answer is durable; same payload the segment fallback used to carry).
    final_meta = final_row["extra_metadata"]
    assert final_meta["reflection_outcome"] == "passed"
    assert final_meta["reflection_attempts"] == 2
    assert final_meta["reflection_max_attempts"] == 2
    assert final_meta["reflection_forced_final"] is False
    assert final_meta["final_response"] is True
    assert final_meta["reflection_history"] == [
        {
            "attempt": 1,
            "max_attempts": 2,
            "outcome": "failed",
            "critique": "needs revision",
        },
        {
            "attempt": 2,
            "max_attempts": 2,
            "outcome": "passed",
        },
    ]


@pytest.mark.asyncio
async def test_refinement_event_omits_conversation_id_when_absent():
    """When the run has no ``conversation_id``, the payload must omit the key.

    Frontend consumers treat key-absence as "no conversation" — a stray null
    would break that contract.
    """
    agent = _ReflectionAgent(
        reflect_outcomes=[
            ("failed", "needs revision"),
            ("passed", ""),
        ]
    )

    events: list[Event] = []
    with (
        patch(
            "framework.agents.agent.ExecutionService.record_agent_text_segment",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "framework.agents.agent.ExecutionService.log_execution_metrics",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        async for event in agent.run(
            input="explain reflection",
            stream=True,
            verbose=True,
            call_id="root_call",
            # conversation_id deliberately omitted — relies on the Agent.run default (None).
            conversation_history=[],
        ):
            events.append(event)

    refinement_event = _reject_refinement_events(events)[0]
    assert refinement_event.content == {
        "reflection_attempt": 1,
        "reflection_max_attempts": 2,
        "reflection_outcome": "failed",
        "reflection_reason": "needs revision",
    }


@pytest.mark.asyncio
async def test_refinement_event_absent_when_reflection_disabled():
    """Reflection disabled means the reject branch is never entered, so no
    refining event can ever fire — guards against the event accidentally
    being emitted from somewhere else.
    """

    class _NoReflectAgent(Agent):
        def __init__(self):
            super().__init__(
                name="NoReflectAgent", enable_reflection=False, max_turns=2, llm_config={"model": "openai/gpt-5.4"}
            )

        async def chat(self, messages, context, **_kwargs):  # noqa: ARG002
            yield (
                Event.delta(
                    call_id=context.call_id,
                    content="Only draft — no reflection.",
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id,
                    metadata=context.metadata,
                    seq=context.next_seq(),
                ),
                None,
            )
            yield (
                None,
                ChatTurnPayload(
                    final_response="Only draft — no reflection.",
                    tool_calls=[],
                    reasoning_summary=None,
                    thinking_blocks=None,
                    reasoning_items=None,
                ),
            )

    agent = _NoReflectAgent()
    events: list[Event] = []
    with (
        patch(
            "framework.agents.agent.ExecutionService.record_agent_text_segment",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "framework.agents.agent.ExecutionService.log_execution_metrics",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        async for event in agent.run(
            input="hi",
            stream=True,
            verbose=True,
            call_id="root_call",
            conversation_history=[],
        ):
            events.append(event)

    assert [e for e in events if e.type == EventType.REFINEMENT] == []


@pytest.mark.asyncio
async def test_reflection_refine_verdict_triggers_refine_turn_under_verbose_false():
    """Under the API default ``verbose=False``, a reflection "refine" verdict
    must still discard the rejected draft and run a refine turn.

    The agent generates the reflection capability call_id and binds the END
    result on ``event.call_id``, so capture no longer depends on a verbose-only
    START event. Without that, reflection would silently treat every draft as
    passed when ``verbose=False`` (the endpoint default) — the rejected first
    draft would reach the user and no refine turn would ever fire.
    """
    agent = _ReflectionAgent(
        reflect_outcomes=[
            ("failed", "first draft missed the user's actual question"),
            ("passed", ""),
        ]
    )

    events: list[Event] = []
    with (
        patch(
            "framework.agents.agent.ExecutionService.record_agent_text_segment",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "framework.agents.agent.ExecutionService.log_execution_metrics",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        async for event in agent.run(
            input="explain reflection",
            stream=True,
            verbose=False,
            call_id="root_call",
            conversation_history=[],
        ):
            events.append(event)

    # The reject branch fired: a refinement (reject) event is emitted.
    reject_events = [
        e
        for e in events
        if e.type == EventType.REFINEMENT
        and isinstance(e.content, dict)
        and e.content.get("reflection_outcome") == "failed"
    ]
    assert len(reject_events) == 1, "a refine verdict must fire the reject branch even with verbose=False"

    # The rejected first draft must be discarded and the refined draft kept —
    # proof the refine turn actually ran.
    root_delta_contents = [
        e.content
        for e in events
        if e.type == EventType.DELTA and e.call_id == "root_call" and isinstance(e.content, str)
    ]
    assert _REFINED_DRAFT in root_delta_contents
    assert _FIRST_DRAFT not in root_delta_contents


class _NullToolExecutor:
    """Tool executor stub: yields a single sentinel event and runs no tools.

    ``_dispatch_tool_calls`` ends at ``executor.execute``; a stub that yields
    one event is enough to drive the buffered-flush logic under test.
    """

    async def execute(self, **_kwargs: Any) -> AsyncIterator[Event]:
        yield Event.delta(
            call_id="root_call",
            content="<tool ran>",
            parent_call_id=None,
            root_call_id="root_call",
            seq=900,
        )


def _dispatch_run_state() -> _RunState:
    return _RunState(
        request_context=RuntimeContext(memory_enabled=True),
        response_chain=SimpleNamespace(),
        executor=_NullToolExecutor(),
        params=LLMCallOverrides(),
        system_messages=[],
        tools=[],
        injection_invariants=RuntimeContextInvariants(),
        max_turns=5,
        max_reflection_attempts=3,
        effective_reflection=True,
        original_user_content="hi",
        reflection_history=[],
        turn_state=TurnState(),
        llmobs_handle=None,
        execution_start=0.0,
    )


@pytest.mark.asyncio
async def test_pre_tool_preamble_deltas_reach_stream_when_reflection_on():
    """When reflection is on and a turn dispatches tool calls, the buffered
    pre-tool content deltas must be flushed to the client, not dropped.

    Reflection only evaluates final no-tool-call turns, so a preamble before a
    tool call can never be rejected — dropping it would diverge the live stream
    from the durable row (persisted as completed). The ``last_assistant_content``
    streamed flag must be ``True`` so the forced-final fallback does not re-emit
    already-streamed text.
    """
    agent = _ReflectionAgent(reflect_outcomes=[("passed", "")])
    context = ExecutionContext(
        call_id="root_call",
        stream=True,
        verbose=False,
        conversation_id=None,
    )
    run_state = _dispatch_run_state()
    preamble = Event.delta(
        call_id="root_call",
        content="Let me look that up. ",
        parent_call_id=None,
        root_call_id="root_call",
        seq=10,
    )
    turn_result = ChatTurnResult(
        content="Let me look that up. ",
        tool_calls=[{"id": "call_1", "function": {"name": "noop", "arguments": "{}"}}],
        reasoning="",
        content_start_seq=10,
        reasoning_start_seq=None,
        durable_text_part_id="part_pre_tool",
    )

    emitted: list[Event] = []
    async for event in agent._dispatch_tool_calls(
        context=context,
        run_state=run_state,
        turn_result=turn_result,
        buffered_events=[preamble],
    ):
        emitted.append(event)

    preamble_deltas = [e.content for e in emitted if e.type == EventType.DELTA and e.content == "Let me look that up. "]
    assert preamble_deltas == ["Let me look that up. "], "pre-tool preamble must be flushed to the client stream"

    # The flag drives the forced-final fallback: the preamble IS streamed now,
    # so the fallback must not re-emit it.
    assert run_state.turn_state.last_assistant_content_streamed is True
    assert run_state.turn_state.last_assistant_content == "Let me look that up. "
