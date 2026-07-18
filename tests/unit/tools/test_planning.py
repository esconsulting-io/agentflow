"""Agent-authored ``planning`` tool: creation, validation, and live delta.

The agent passes the title and step bodies directly; there is no second LLM call.
"""

from types import SimpleNamespace

import pytest

from framework.exceptions import ToolError
from framework.services.artifact_service import ArtifactService
from framework.tools.runtime_context import build_tool_runtime_context
from tools.internal import planning
from tools.internal.plan_contract import MAX_PLAN_STEP_CONTENT_CHARS, MAX_PLAN_STEPS, MAX_PLAN_TITLE_CHARS

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_CONV_ID = "conv_plan"
_MSG_ID = "msg_plan"
_KWARGS = {
    "runtime": build_tool_runtime_context(
        call_id="call_planning",
        conversation_id=_CONV_ID,
        message_id=_MSG_ID,
    )
}


class _FakeArtifactStore:
    def __init__(self) -> None:
        self.create_calls: list[dict] = []

    async def create_artifact(self, **kwargs):
        self.create_calls.append(kwargs)
        return SimpleNamespace(
            id="art_plan_1",
            artifact_type=kwargs["artifact_type"],
            conversation_id=kwargs["conversation_id"],
            content=kwargs["content"],
            state={},
            created_at=None,
            updated_at=None,
        )


def _install_store(monkeypatch: pytest.MonkeyPatch) -> _FakeArtifactStore:
    store = _FakeArtifactStore()
    monkeypatch.setattr(ArtifactService, "create_artifact", store.create_artifact)
    return store


async def _run(**call_kwargs) -> list:
    return [item async for item in planning.planning(**call_kwargs)]


async def test_planning_creates_single_artifact_with_title_and_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _install_store(monkeypatch)

    results = await _run(title="Onboard ACME to health scores", steps=["  Pull ARR  ", "Compute score"], **_KWARGS)

    assert len(store.create_calls) == 1, "exactly one artifact is created, no second LLM call"
    call = store.create_calls[0]
    assert call["artifact_type"] == "draft_plan"
    assert call["validate_content"] is False
    content = call["content"]
    assert content == {
        "version": 1,
        "title": "Onboard ACME to health scores",
        "steps": [
            {"id": "step_1", "content": "Pull ARR", "status": "pending", "order": 0},
            {"id": "step_2", "content": "Compute score", "status": "pending", "order": 1},
        ],
    }
    assert "plan_uuid" not in content
    assert "original_query" not in content

    tool_result = results[-1]
    assert tool_result["kind"] == "artifact_output"
    assert tool_result["artifact_id"] == "art_plan_1"
    assert tool_result["artifact_type"] == "draft_plan"
    assert tool_result["version"] == 1
    assert tool_result["title"] == "Onboard ACME to health scores"
    assert "plan_uuid" not in tool_result
    assert tool_result["steps"] == content["steps"]


async def test_planning_emits_live_delta_before_tool_result(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_store(monkeypatch)

    results = await _run(title="Ship the plan", steps=["Do the thing"], **_KWARGS)

    assert len(results) == 2
    live_delta, tool_result = results
    assert live_delta["type"] == "artifact_result_delta"
    assert live_delta["artifact_id"] == "art_plan_1"
    assert live_delta["artifact_type"] == "draft_plan"
    assert live_delta["presentation_kind"] == "artifact_output"
    assert live_delta["conversation_id"] == _CONV_ID
    assert live_delta["content"]["steps"][0]["content"] == "Do the thing"
    assert "type" not in tool_result
    assert tool_result["kind"] == "artifact_output"


async def test_planning_rejects_empty_title(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _install_store(monkeypatch)
    with pytest.raises(ToolError, match="title is required"):
        await _run(title="   ", steps=["Do it"], **_KWARGS)
    assert store.create_calls == []


async def test_planning_rejects_oversized_title(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _install_store(monkeypatch)
    with pytest.raises(ToolError, match="title cannot exceed"):
        await _run(title="x" * (MAX_PLAN_TITLE_CHARS + 1), steps=["Do it"], **_KWARGS)
    assert store.create_calls == []


async def test_planning_rejects_empty_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _install_store(monkeypatch)
    with pytest.raises(ToolError, match="steps must be a non-empty list"):
        await _run(title="Plan", steps=[], **_KWARGS)
    assert store.create_calls == []


async def test_planning_rejects_blank_step(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _install_store(monkeypatch)
    with pytest.raises(ToolError, match="step 2 must be a non-empty string"):
        await _run(title="Plan", steps=["First", "   "], **_KWARGS)
    assert store.create_calls == []


async def test_planning_rejects_too_many_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _install_store(monkeypatch)
    with pytest.raises(ToolError, match="cannot include more than"):
        await _run(title="Plan", steps=["step"] * (MAX_PLAN_STEPS + 1), **_KWARGS)
    assert store.create_calls == []


async def test_planning_rejects_oversized_step(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _install_store(monkeypatch)
    with pytest.raises(ToolError, match="step 1 cannot exceed"):
        await _run(title="Plan", steps=["x" * (MAX_PLAN_STEP_CONTENT_CHARS + 1)], **_KWARGS)
    assert store.create_calls == []


async def test_planning_requires_conversation_id(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_store(monkeypatch)
    with pytest.raises(ToolError, match="requires conversation_id"):
        await _run(
            title="Plan",
            steps=["Do it"],
            runtime=build_tool_runtime_context(call_id="call_planning", message_id=_MSG_ID),
        )
