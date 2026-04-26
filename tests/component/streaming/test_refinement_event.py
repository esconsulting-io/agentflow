"""
Tests for the ``refinement`` SSE event emitted when the reflection
layer rejects a buffered preamble.

When reflection decides the LLM's first draft is inadequate, the buffered
delta text is discarded and the agent makes another turn to produce a
refined response. During that pause the client sees nothing, which users
read as a hang. The backend emits a single ``refinement`` event
between the last (discarded) preamble chunk and the first refined chunk
so the UI can show a "Refining response..." hint.

The negative case also matters: when reflection accepts the preamble, the
event must NOT fire, otherwise the hint would flash on every turn.
"""

from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from framework.agents.agent import Agent
from framework.models.executable import Event, EventMetadata, EventType
from framework.services import ServiceRegistry

pytestmark = [
    pytest.mark.core,
    pytest.mark.mock_only,
    pytest.mark.streaming,
]


class _ReflectionAgent(Agent):
    """Minimal agent that returns a content-only stream on each turn.

    ``_reflect_outcomes`` is a list of ``(adequate: bool, critique: str)``
    tuples consumed by the stubbed ``reflect`` method, one per turn. The
    ``chat`` method returns distinct text on each turn so tests can assert
    which delta is preamble (discarded) and which is the refined reply
    (kept).
    """

    def __init__(self, reflect_outcomes: list[tuple[bool, str]]):
        super().__init__(
            name="ReflectionAgent",
            enable_planning=False,
            enable_reflection=True,
            max_turns=5,
        )
        # Framework allows up to 3 reflection attempts by default; bump to
        # the outcome list length so the test controls every attempt.
        self.config.max_reflection_attempts = max(len(reflect_outcomes), 1)
        self._reflect_outcomes = list(reflect_outcomes)
        self._chat_turn = 0
        # Per-turn text for the preamble / refined draft. Using distinct
        # strings keeps assertions unambiguous.
        self._turn_text = [
            "First draft — likely rejected.",
            "Refined draft — should be kept.",
            "Third draft — shouldn't be reached.",
        ]

    async def chat(self, messages, context, **_kwargs) -> AsyncIterator[Event]:  # noqa: ARG002
        self._chat_turn += 1
        text = self._turn_text[min(self._chat_turn - 1, len(self._turn_text) - 1)]
        yield Event.delta(
            call_id=context.call_id,
            content=text,
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
            seq=context.next_seq(),
        )

    async def reflect(
        self,
        response: str,  # noqa: ARG002
        original_query: str,  # noqa: ARG002
        conversation_history: list[dict[str, Any]] | None = None,  # noqa: ARG002
        call_id: str | None = None,  # noqa: ARG002
        verbose: bool | None = None,  # noqa: ARG002
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        conversation_id: str | None = None,  # noqa: ARG002
        message_id: str | None = None,  # noqa: ARG002
        model: str | None = None,  # noqa: ARG002
        temperature: float | None = None,  # noqa: ARG002
    ) -> AsyncIterator[Event]:
        if not self._reflect_outcomes:
            raise AssertionError("reflect() invoked beyond configured outcomes")
        adequate, critique = self._reflect_outcomes.pop(0)
        reflection_call_id = f"reflection_{len(self._reflect_outcomes)}"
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
            result={"adequate": adequate, "critique": critique},
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            seq=1,
        )


@pytest.fixture(autouse=True)
def _reset_services():
    ServiceRegistry.clear()

    class _DummyLLMService:
        pass

    ServiceRegistry.register("llm_service", _DummyLLMService())
    yield
    ServiceRegistry.clear()


@pytest.mark.asyncio
async def test_refinement_event_emitted_when_preamble_rejected():
    """When reflection rejects the first draft, a single refinement
    event must appear between the discarded preamble and the refined draft.
    """
    agent = _ReflectionAgent(
        reflect_outcomes=[
            (False, "First draft missed the user's actual question"),
            (True, ""),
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

    refining_events = [e for e in events if e.type == EventType.REFINEMENT]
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
    assert "Refined draft — should be kept." in delta_contents
    assert "First draft — likely rejected." not in delta_contents, (
        "Rejected preamble must never be yielded to the client stream"
    )

    # Ordering: the refining event must appear strictly before the first
    # refined delta so the UI hint renders during the pause rather than
    # after the refined text has started streaming.
    refining_idx = events.index(refining_event)
    refined_delta_idx = next(
        i
        for i, e in enumerate(events)
        if e.type == EventType.DELTA and e.call_id == "root_call" and e.content == "Refined draft — should be kept."
    )
    assert refining_idx < refined_delta_idx, "refinement must be emitted before the refined response starts"


@pytest.mark.asyncio
async def test_refinement_event_not_emitted_when_preamble_accepted():
    """When reflection accepts the first draft, no refinement
    event is emitted — otherwise the UI would flash a spurious hint every
    turn that reflection happens to run.
    """
    agent = _ReflectionAgent(reflect_outcomes=[(True, "")])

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

    refining_events = [e for e in events if e.type == EventType.REFINEMENT]
    assert refining_events == [], (
        f"Expected zero refinement events on accepted reflection, got {len(refining_events)} "
        f"(full types: {[e.type.value for e in events]})"
    )

    # Sanity check: the preamble should now be visible to the client since
    # reflection accepted it.
    root_deltas = [
        e for e in events if e.type == EventType.DELTA and e.call_id == "root_call" and isinstance(e.content, str)
    ]
    delta_contents = [e.content for e in root_deltas]
    assert "First draft — likely rejected." in delta_contents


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
            (False, "needs revision"),
            (True, ""),
        ]
    )

    events: list[Event] = []
    with (
        patch(
            "framework.agents.agent.ExecutionService.record_agent_text_segment",
            new_callable=AsyncMock,
            return_value=None,
        ) as record_agent_text_segment,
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
        ):
            events.append(event)

    refining_event = next(e for e in events if e.type == EventType.REFINEMENT)

    assert isinstance(refining_event.content, dict)
    assert refining_event.content == {
        "conversation_id": "conv_test_refining",
        "reflection_attempt": 1,
        "reflection_max_attempts": 2,
        "reflection_adequate": False,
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
        "reflection_adequate": False,
        "reflection_reason": "needs revision",
    }

    final_part = next(call for call in persisted_calls if call["content"] == "Refined draft — should be kept.")
    assert final_part["extra_metadata"]["reflection_adequate"] is True
    assert final_part["extra_metadata"]["reflection_attempts"] == 2
    assert final_part["extra_metadata"]["reflection_max_attempts"] == 2
    assert final_part["extra_metadata"]["reflection_forced_final"] is False
    assert final_part["extra_metadata"]["reflection_history"] == [
        {
            "attempt": 1,
            "max_attempts": 2,
            "adequate": False,
            "critique": "needs revision",
        },
        {
            "attempt": 2,
            "max_attempts": 2,
            "adequate": True,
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
            (False, "needs revision"),
            (True, ""),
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

    refinement_event = next(e for e in events if e.type == EventType.REFINEMENT)
    assert refinement_event.content == {
        "reflection_attempt": 1,
        "reflection_max_attempts": 2,
        "reflection_adequate": False,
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
                name="NoReflectAgent",
                enable_planning=False,
                enable_reflection=False,
                max_turns=2,
            )

        async def chat(self, messages, context, **_kwargs) -> AsyncIterator[Event]:  # noqa: ARG002
            yield Event.delta(
                call_id=context.call_id,
                content="Only draft — no reflection.",
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
                metadata=context.metadata,
                seq=context.next_seq(),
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
