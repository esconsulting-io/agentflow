"""Reflection-rejected drafts must not orphan persisted artifact rows.

When ``will_reflect`` is on, the draft turn streams through the real
``ArtifactMiddleware``, which persists artifact rows *immediately* as the
``<report>`` tag opens/closes. The report's client-facing events are
buffered and discarded if reflection rejects the draft — but the artifact
rows it wrote were not. That leaves a persisted artifact for content the
user never received.

These tests drive the real agent turn loop + real ``ArtifactMiddleware``
(via a fake LLM stream) against a stateful in-memory ``ArtifactService``,
and assert the persisted artifact's terminal ``stream_status``:

- reject  -> ``error`` (excluded from the ``needs_review`` marker gate,
  ``artifact_review_markers._UNUSABLE_STREAM_STATUSES`` — never an
  actionable draft the user can see/act on)
- accept  -> ``complete`` (a real reviewable artifact; no regression)
- no reflection -> ``complete`` (path unchanged)
- cancel mid-draft-with-artifact under ``will_reflect`` -> the supersede
  path is never entered (reflection never ran), so the artifact is rescued
  into the terminal ``cancelled`` state instead of remaining reviewable.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import ExitStack
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from framework.agents.agent import Agent
from framework.execution.runtime_context import RuntimeContext
from framework.models.executable import Event, EventType
from framework.services import ServiceRegistry
from framework.services.artifact_review_markers import _UNUSABLE_STREAM_STATUSES
from framework.services.execution_contract import TERMINAL_OUTCOME_USER_STOPPED
from tests.fixtures.nonpersistent_agent import nonpersistent_agent_admission
from tests.fixtures.runtime_resources import bind_runtime_artifact_types_fixture
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy
from tests.utils.mock_services import MockLLMService

pytestmark = [
    pytest.mark.core,
    pytest.mark.mock_only,
    pytest.mark.streaming,
]


@pytest.fixture(autouse=True)
def _tenant_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(
        monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4", "openai/gpt-5.4-mini"}), tenant_id="tenant-a"
    )


# A complete, well-formed report artifact. Streamed as the model's
# turn-1 output so the real middleware creates + finalizes a real row.
_DRAFT_XML = (
    "Here is your report: "
    "<report><title>Q3 numbers</title>"
    "<content>The Q3 figures are attached for your review.</content>"
    "</report>"
)


class _FakeArtifactStore:
    """Stateful in-memory stand-in for ``ArtifactService``.

    Records create/content/state writes and merges ``state`` exactly like
    the real DB (``{**previous, **patch}``), so ``get_artifact`` reflects
    the latest persisted ``stream_status`` — which is what the
    reflection-reject supersede path reads back.
    """

    def __init__(self) -> None:
        self.artifacts: dict[str, SimpleNamespace] = {}
        self._counter = 0

    def _row(self, artifact_id: str, artifact_type: str, content: dict, state: dict) -> SimpleNamespace:
        return SimpleNamespace(
            id=artifact_id,
            conversation_id="conv_reflect_orphan",
            artifact_type=artifact_type,
            content=content,
            state=state,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )

    async def create_artifact(
        self,
        *,
        conversation_id: str,  # noqa: ARG002
        artifact_type: str,
        content: dict,
        created_by_part_id: str,  # noqa: ARG002
        artifact_id: str | None = None,
        state: dict | None = None,
        validate_content: bool = True,  # noqa: ARG002
    ) -> SimpleNamespace:
        self._counter += 1
        aid = artifact_id or f"art_fake_{self._counter:03d}"
        row = self._row(aid, artifact_type, dict(content), dict(state or {}))
        self.artifacts[aid] = row
        return row

    async def create_artifact_with_context(self, **kwargs: Any) -> SimpleNamespace:
        return await self.create_artifact(**kwargs)

    async def get_artifact(self, artifact_id: str) -> SimpleNamespace | None:
        return self.artifacts.get(artifact_id)

    async def update_artifact_content(
        self,
        *,
        artifact_id: str,
        content: dict,
        updated_by_part_id: str,  # noqa: ARG002
        expected_version: int | None = None,  # noqa: ARG002
        validate_content: bool = True,  # noqa: ARG002
        bump_conversation_activity: bool = True,  # noqa: ARG002
    ) -> SimpleNamespace | None:
        row = self.artifacts.get(artifact_id)
        if row is None:
            return None
        row.content = dict(content)
        row.updated_at = datetime.now(timezone.utc)
        return row

    async def update_artifact_content_state_with_context(
        self,
        *,
        artifact_id: str,
        content: dict,
        state: dict,
        updated_by_part_id: str,
        validate_content: bool = True,
        write_context: bool = True,  # noqa: ARG002
        supersedes_artifact_id: str | None = None,
    ) -> SimpleNamespace | None:
        row = await self.update_artifact_content(
            artifact_id=artifact_id,
            content=content,
            updated_by_part_id=updated_by_part_id,
            validate_content=validate_content,
        )
        if row is None:
            return None
        await self.update_artifact_state(artifact_id, state)
        return row

    async def update_artifact_state(self, artifact_id: str, state: dict) -> SimpleNamespace | None:
        row = self.artifacts.get(artifact_id)
        if row is None:
            return None
        row.state = {**row.state, **state}
        row.updated_at = datetime.now(timezone.utc)
        return row

    def is_internal_artifact_type(self, artifact_type: str) -> bool:  # noqa: ARG002
        return False

    def sole_artifact(self) -> SimpleNamespace:
        assert len(self.artifacts) == 1, f"expected exactly one artifact, got {list(self.artifacts)}"
        return next(iter(self.artifacts.values()))


class _ReflectionDraftAgent(Agent):
    """Real agent whose ``reflect`` outcome is scripted per turn.

    ``chat`` is NOT overridden — the real streaming method + real
    ``ArtifactMiddleware`` run against the ``MockLLMService`` stream so the
    artifact rows are persisted exactly as in production.
    """

    def __init__(
        self,
        reflect_outcomes: list[tuple[bool, str]],
        *,
        llm_service: Any,
        enable_reflection: bool,
    ) -> None:
        # Pass the mock LLM service in at construction: anything that touches
        # ``self.memory_manager`` (below) resolves the ``llm_service``
        # cached_property, so a registry-only mock would be shadowed by the
        # real auto-initialized service.
        super().__init__(
            name="ReflectionDraftAgent",
            enable_reflection=enable_reflection,
            max_turns=4,
            llm_service=llm_service,
            llm_config={"model": "openai/gpt-5.4"},
        )
        self.config.max_reflection_attempts = max(len(reflect_outcomes), 1)
        self._reflect_outcomes = list(reflect_outcomes)
        # No real DB: history management is a pass-through.
        self.memory_manager.manage_conversation_history = AsyncMock(side_effect=lambda history, **_kwargs: history)

    async def bind_runtime_artifact_types(
        self,
        request_context: RuntimeContext,  # noqa: ARG002
        *,
        tool_names: frozenset[str] | None = None,  # noqa: ARG002
        omit_unavailable_producers: bool = True,  # noqa: ARG002
    ) -> frozenset[str]:
        # No real DB: the scenario's agent is assigned exactly the report artifact.
        bind_runtime_artifact_types_fixture(frozenset({"report"}))
        return frozenset({"report"})

    async def reflect(
        self,
        response: str,  # noqa: ARG002
        original_query: str,  # noqa: ARG002
        conversation_history: list[dict[str, Any]] | None = None,  # noqa: ARG002
        reflection_model: str | None = None,  # noqa: ARG002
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
        passed, critique = self._reflect_outcomes.pop(0)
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
            result={"outcome": "passed" if passed else "failed", "critique": critique},
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            seq=1,
        )


@pytest.fixture
def fake_store(monkeypatch) -> _FakeArtifactStore:
    """Patch ArtifactService with a stateful fake.

    Patched in the ``artifact_middleware`` module namespace, which is the
    namespace ``supersede_streamed_artifacts`` resolves through too, so the
    middleware persistence AND the reject-path supersede share one store.
    """
    store = _FakeArtifactStore()
    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
        store.create_artifact,
    )
    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.ArtifactService.create_artifact_with_context",
        store.create_artifact_with_context,
    )
    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.ArtifactService.get_artifact",
        store.get_artifact,
    )
    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.ArtifactService.update_artifact_content",
        store.update_artifact_content,
    )
    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.ArtifactService.update_artifact_content_state_with_context",
        store.update_artifact_content_state_with_context,
    )
    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.ArtifactService.update_artifact_state",
        store.update_artifact_state,
    )
    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.ArtifactService.is_internal_artifact_type",
        store.is_internal_artifact_type,
    )
    return store


@pytest.fixture(autouse=True)
def _reset_services():
    original = ServiceRegistry._services.copy()
    ServiceRegistry._services.clear()
    yield
    ServiceRegistry._services.clear()
    ServiceRegistry._services.update(original)


def _persistence_patches():
    """No-DB stubs for the agent-text / metrics / injection side-channels."""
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
            "framework.agents.agent.enqueue_outbox_and_apply",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "framework.agents.agent.ExecutionService.begin_assistant_message_state",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "framework.agents.agent.ExecutionService.checkpoint_assistant_message_state",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "framework.agents.agent.ExecutionService.supersede_assistant_message_state",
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


async def _run(agent: _ReflectionDraftAgent) -> list[Event]:
    events: list[Event] = []
    with ExitStack() as stack:
        stack.enter_context(nonpersistent_agent_admission())
        for patcher in _persistence_patches():
            stack.enter_context(patcher)
        async for event in agent.run(
            input="draft an email to my boss",
            stream=True,
            verbose=True,
            call_id="root_call",
            conversation_id="conv_reflect_orphan",
            conversation_history=[],
            history_preloaded=True,
        ):
            events.append(event)
    return events


@pytest.mark.asyncio
async def test_rejected_draft_artifact_is_not_left_user_visible(fake_store):
    """Reflection rejects the first draft (which produced an artifact); the
    refined second draft is accepted. The artifact the user never saw must
    end terminal-``error`` so the review-marker gate suppresses it — it is
    not left as a real/in-progress, actionable draft.
    """
    # Turn 1 streams the draft (rejected); turn 2 is the refined reply.
    agent = _ReflectionDraftAgent(
        reflect_outcomes=[(False, "Wrong recipient — fix it"), (True, "")],
        enable_reflection=True,
        llm_service=MockLLMService(responses=[_DRAFT_XML, "Done — the email is ready."]),
    )

    events = await _run(agent)

    # The rejected draft's artifact row still exists but is terminal-error,
    # which is exactly the state the needs_review projection refuses to
    # surface as an actionable draft.
    artifact = fake_store.sole_artifact()
    assert artifact.state.get("stream_status") == "error", (
        f"rejected-draft artifact must be terminal-error, got state={artifact.state}"
    )
    assert "error" in _UNUSABLE_STREAM_STATUSES  # the suppression-gate contract this relies on

    # The rejected draft body must never have reached the client stream.
    root_delta_text = "".join(
        e.content
        for e in events
        if e.type == EventType.DELTA and e.call_id == "root_call" and isinstance(e.content, str)
    )
    assert "Q3 figures are attached" not in root_delta_text, "rejected draft content must not be streamed to the user"
    assert "Done — the email is ready." in root_delta_text


@pytest.mark.asyncio
async def test_accepted_draft_artifact_is_persisted_complete(fake_store):
    """Reflection accepts the first draft -> the artifact is a real,
    reviewable record (``stream_status=complete``). No regression on the
    accept path.
    """
    agent = _ReflectionDraftAgent(
        reflect_outcomes=[(True, "")],
        enable_reflection=True,
        llm_service=MockLLMService(responses=[_DRAFT_XML]),
    )

    events = await _run(agent)

    artifact = fake_store.sole_artifact()
    assert artifact.state.get("stream_status") == "complete", (
        f"accepted-draft artifact must be complete, got state={artifact.state}"
    )
    assert artifact.state.get("stream_status") not in _UNUSABLE_STREAM_STATUSES

    # Accepted preamble + artifact marker are visible to the client.
    root_delta_text = "".join(
        e.content
        for e in events
        if e.type == EventType.DELTA and e.call_id == "root_call" and isinstance(e.content, str)
    )
    assert "Here is your report:" in root_delta_text
    assert "<artifact-marker" in root_delta_text


@pytest.mark.asyncio
async def test_non_reflect_turn_artifact_unchanged(fake_store):
    """With reflection disabled the draft path is untouched: the artifact
    persists ``complete`` and the draft is streamed live to the user.
    """
    agent = _ReflectionDraftAgent(
        reflect_outcomes=[(True, "")],
        enable_reflection=False,
        llm_service=MockLLMService(responses=[_DRAFT_XML]),
    )

    events = await _run(agent)

    artifact = fake_store.sole_artifact()
    assert artifact.state.get("stream_status") == "complete", (
        f"non-reflect artifact must be complete, got state={artifact.state}"
    )

    # Non-reflect path streams the draft preamble live (no buffering).
    root_delta_text = "".join(
        e.content
        for e in events
        if e.type == EventType.DELTA and e.call_id == "root_call" and isinstance(e.content, str)
    )
    assert "Here is your report:" in root_delta_text
    assert "<artifact-marker" in root_delta_text


@pytest.mark.asyncio
async def test_cancel_mid_draft_under_reflection_does_not_introduce_orphan(fake_store):
    """Cancel mid-draft-with-artifact under ``will_reflect``: this fix must
    not alter the pre-existing cancel outcome.

    The reflection-reject supersede only fires when reflection actually
    *rejects* a completed draft. A cancellation interrupts the draft before
    reflection runs, so ``reflect`` is never invoked and the supersede path
    is never entered — the artifact's terminal state is exactly whatever
    pristine es/main produces for an interrupted stream, unchanged by this
    PR.

    NOTE: cancelled artifacts are excluded from the review marker gate, like
    error artifacts, but preserve the more precise lifecycle reason.
    """
    cancel_token = asyncio.Event()

    class _CancelMidDraftLLM(MockLLMService):
        """Streams the artifact opening, then trips cancellation mid-tag."""

        async def create_stream(self, *_a, **_k):  # noqa: ANN002, ANN003
            for piece in (
                "Here is your report: ",
                "<report><title>Q3 numbers</title>",
                "<content>The Q3 figures",
            ):
                yield SimpleNamespace(
                    choices=[SimpleNamespace(delta=SimpleNamespace(content=piece), finish_reason=None)]
                )
            cancel_token.set()
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content=" are attached."), finish_reason=None)]
            )
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(), finish_reason="stop")])

    agent = _ReflectionDraftAgent(
        reflect_outcomes=[(True, "")],
        enable_reflection=True,
        llm_service=_CancelMidDraftLLM(responses=["unused"]),
    )

    events: list[Event] = []
    with ExitStack() as stack:
        stack.enter_context(nonpersistent_agent_admission())
        for patcher in _persistence_patches():
            stack.enter_context(patcher)
        async for event in agent.run(
            input="draft an email to my boss",
            stream=True,
            verbose=True,
            call_id="root_call",
            conversation_id="conv_reflect_orphan",
            conversation_history=[],
            history_preloaded=True,
            cancellation_token=cancel_token,
        ):
            events.append(event)

    # ``run()`` catches the mid-stream OperationCancelled and surfaces it as
    # a terminal cancelled end event (it does not propagate out of the generator).
    assert any(
        e.type == EventType.END
        and isinstance(e.content, dict)
        and e.content.get("result", {}).get("terminal_outcome") == TERMINAL_OUTCOME_USER_STOPPED
        for e in events
    ), "cancellation must surface as a terminal cancelled end event"

    # Reflection never ran (the draft was cancelled before it completed), so
    # the reject-supersede path was never entered. The stream rescue path
    # still marks the in-flight artifact terminal and non-reviewable.
    assert agent._reflect_outcomes == [(True, "")], "reflect() must not have been consumed — cancel precedes reflection"
    artifact = fake_store.sole_artifact()
    assert artifact.state.get("stream_status") == "cancelled"
    assert artifact.state.get("failure_reason", "").startswith("stream_exception: OperationCancelled")
