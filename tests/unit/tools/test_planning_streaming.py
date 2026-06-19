import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.cancellation import OperationCancelled
from framework.exceptions import ToolError
from tools.internal import planning

pytestmark = [pytest.mark.unit]


def _llm_stream_chunk(content: str) -> SimpleNamespace:
    return SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=content))])


async def _llm_stream(*pieces: str, error: Exception | None = None):
    for piece in pieces:
        yield _llm_stream_chunk(piece)
    if error is not None:
        raise error


def _planning_response_payload(response_format: dict, steps: list[str]) -> str:
    schema = response_format["json_schema"]["schema"]
    properties = schema["properties"]
    plan_uuid = properties["plan_uuid"]["enum"][0]
    original_query = properties["original_query"]["enum"][0]
    return json.dumps(
        {
            "plan_uuid": plan_uuid,
            "version": 1,
            "original_query": original_query,
            "steps": [
                {
                    "id": f"step_{index + 1}",
                    "content": step,
                    "status": "pending",
                    "order": index,
                }
                for index, step in enumerate(steps)
            ],
        }
    )


class _FakeArtifactStore:
    def __init__(self) -> None:
        self.artifacts: dict[str, SimpleNamespace] = {}
        self.create_calls: list[dict] = []
        self.update_content_calls: list[dict] = []
        self.update_state = AsyncMock(side_effect=self._update_state)

    def artifact_for(
        self,
        *,
        artifact_id: str,
        artifact_type: str,
        conversation_id: str,
        content: dict,
        state: dict | None = None,
        created_by_part_id: str | None = None,
        updated_by_part_id: str | None = None,
    ) -> SimpleNamespace:
        artifact = SimpleNamespace(
            id=artifact_id,
            artifact_type=artifact_type,
            conversation_id=conversation_id,
            content=content,
            state=state or {},
            created_by_part_id=created_by_part_id,
            updated_by_part_id=updated_by_part_id,
            created_at=None,
            updated_at=None,
        )
        self.artifacts[artifact_id] = artifact
        return artifact

    async def create_artifact(self, **kwargs):
        self.create_calls.append(kwargs)
        return self.artifact_for(
            artifact_id=kwargs.get("artifact_id") or "art_plan_1",
            artifact_type=kwargs["artifact_type"],
            conversation_id=kwargs["conversation_id"],
            content=kwargs["content"],
            state=kwargs.get("state") or {},
            created_by_part_id=kwargs.get("created_by_part_id"),
        )

    async def create_artifact_with_context(self, **kwargs):
        return await self.create_artifact(**kwargs)

    async def update_artifact_content(self, **kwargs):
        self.update_content_calls.append(kwargs)
        artifact = self.artifacts[kwargs["artifact_id"]]
        artifact.content = kwargs["content"]
        artifact.updated_by_part_id = kwargs.get("updated_by_part_id")
        return artifact

    async def update_artifact_content_state_with_context(self, **kwargs):
        self.update_content_calls.append(kwargs)
        artifact = self.artifacts[kwargs["artifact_id"]]
        artifact.content = kwargs["content"]
        artifact.state = {**artifact.state, **kwargs.get("state", {})}
        artifact.updated_by_part_id = kwargs.get("updated_by_part_id")
        return artifact

    async def _update_state(self, artifact_id: str, state: dict):
        artifact = self.artifacts[artifact_id]
        artifact.state = {**artifact.state, **state}
        return artifact


def _patch_planning_artifact_store(monkeypatch: pytest.MonkeyPatch, store: _FakeArtifactStore) -> None:
    for module_path in (
        "tools.internal.planning",
        "framework.streaming.artifact_middleware",
        "framework.tools.streamed_artifact",
    ):
        monkeypatch.setattr(f"{module_path}.ArtifactService.create_artifact", store.create_artifact)
        monkeypatch.setattr(
            f"{module_path}.ArtifactService.create_artifact_with_context",
            store.create_artifact_with_context,
        )
        monkeypatch.setattr(f"{module_path}.ArtifactService.update_artifact_content", store.update_artifact_content)
        monkeypatch.setattr(
            f"{module_path}.ArtifactService.update_artifact_content_state_with_context",
            store.update_artifact_content_state_with_context,
        )
        monkeypatch.setattr(f"{module_path}.ArtifactService.update_artifact_state", store.update_state)


@pytest.mark.asyncio
async def test_planning_streams_draft_plan_artifact_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeLLMService:
        async def create_chat_completion(self, **kwargs):
            response = _planning_response_payload(
                kwargs["response_format"],
                ["  Review current UI  ", "Ship live plan updates"],
            )
            return _llm_stream(
                response[:120],
                response[120:190],
                response[190:],
            )

    def fake_get(*_args, **_kwargs):
        return FakeLLMService()

    store = _FakeArtifactStore()
    get_artifacts = AsyncMock(return_value=[])

    monkeypatch.setattr(planning.ServiceRegistry, "get", fake_get)
    monkeypatch.setattr(planning.ArtifactService, "get_artifacts_by_conversation", get_artifacts)
    _patch_planning_artifact_store(monkeypatch, store)

    results = [
        item
        async for item in planning.planning(
            query="Plan the streaming implementation",
            conversation_id="conv-1",
            message_id="msg-1",
        )
    ]

    result_deltas = [item for item in results if isinstance(item, dict) and item.get("type") == "artifact_result_delta"]
    assert result_deltas[0]["artifact_id"] == "art_plan_1"
    assert result_deltas[0]["artifact_type"] == "draft_plan"
    assert result_deltas[0]["content"] == {}
    assert result_deltas[0]["state"]["stream_status"] == "in_progress"
    in_progress_deltas = [
        item
        for item in result_deltas
        if item.get("state", {}).get("stream_status") == "executing" and item.get("content", {}).get("steps")
    ]
    assert any("Review current UI" in delta["content"]["steps"][0]["content"] for delta in in_progress_deltas)
    assert any(len(delta["content"]["steps"]) == 2 for delta in in_progress_deltas)

    final_delta = result_deltas[-1]
    assert final_delta["artifact_id"] == "art_plan_1"
    assert final_delta["artifact_type"] == "draft_plan"
    assert final_delta["conversation_id"] == "conv-1"
    assert final_delta["content"]["steps"] == [
        {"id": "step_1", "content": "Review current UI", "status": "pending", "order": 0},
        {"id": "step_2", "content": "Ship live plan updates", "status": "pending", "order": 1},
    ]
    assert final_delta["state"]["stream_status"] == "complete"
    assert store.artifacts["art_plan_1"].content == final_delta["content"]

    tool_result = results[-1]
    assert tool_result["artifact_id"] == "art_plan_1"
    assert tool_result["artifact_type"] == "draft_plan"
    assert tool_result["plan_uuid"] == final_delta["content"]["plan_uuid"]
    assert tool_result["steps"] == final_delta["content"]["steps"]

    assert len(store.create_calls) == 1
    assert store.update_content_calls
    assert store.update_state.await_count >= 1


@pytest.mark.asyncio
async def test_planning_stream_accepts_async_iterators_without_aclose(monkeypatch: pytest.MonkeyPatch) -> None:
    class NoCloseStream:
        def __init__(self, response_format: dict) -> None:
            response = _planning_response_payload(response_format, ["Review current UI"])
            self._pieces = iter([response])

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return _llm_stream_chunk(next(self._pieces))
            except StopIteration as exc:
                raise StopAsyncIteration from exc

    class FakeLLMService:
        async def create_chat_completion(self, **kwargs):
            return NoCloseStream(kwargs["response_format"])

    def fake_get(*_args, **_kwargs):
        return FakeLLMService()

    store = _FakeArtifactStore()

    monkeypatch.setattr(planning.ServiceRegistry, "get", fake_get)
    monkeypatch.setattr(planning.ArtifactService, "get_artifacts_by_conversation", AsyncMock(return_value=[]))
    _patch_planning_artifact_store(monkeypatch, store)

    results = [
        item
        async for item in planning.planning(
            query="Plan the streaming implementation",
            conversation_id="conv-1",
            message_id="msg-1",
        )
    ]

    assert results[-1]["artifact_type"] == "draft_plan"
    assert results[-1]["steps"] == [{"id": "step_1", "content": "Review current UI", "status": "pending", "order": 0}]


@pytest.mark.asyncio
async def test_planning_marks_artifact_cancelled_on_operation_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    class CloseAwareStream:
        def __init__(self, response_format: dict) -> None:
            self.closed = False
            response = _planning_response_payload(response_format, ["Partial plan"])
            self._pieces = iter([response[:120]])

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return _llm_stream_chunk(next(self._pieces))
            except StopIteration as exc:
                raise OperationCancelled("call-plan") from exc

        async def aclose(self) -> None:
            self.closed = True

    class FakeLLMService:
        async def create_chat_completion(self, **kwargs):
            nonlocal stream
            stream = CloseAwareStream(kwargs["response_format"])
            return stream

    stream: CloseAwareStream | None = None
    store = _FakeArtifactStore()

    def fake_get(*_args, **_kwargs):
        return FakeLLMService()

    monkeypatch.setattr(planning.ServiceRegistry, "get", fake_get)
    monkeypatch.setattr(planning.ArtifactService, "get_artifacts_by_conversation", AsyncMock(return_value=[]))
    _patch_planning_artifact_store(monkeypatch, store)

    results = []
    with pytest.raises(OperationCancelled):
        async for item in planning.planning(
            query="Plan the streaming implementation",
            conversation_id="conv-1",
            message_id="msg-1",
        ):
            results.append(item)

    store.update_state.assert_awaited()
    assert stream is not None and stream.closed is True
    assert store.artifacts["art_plan_1"].state["stream_status"] == "cancelled"
    assert any(
        isinstance(item, dict)
        and item.get("type") == "artifact_result_delta"
        and item.get("state", {}).get("stream_status") == "executing"
        for item in results
    )
    assert any(
        isinstance(item, dict)
        and item.get("type") == "artifact_result_delta"
        and item.get("state", {}).get("stream_status") == "cancelled"
        for item in results
    )

    partial_content_calls = [call for call in store.update_content_calls if call.get("updated_by_part_id") == "msg-1"]
    assert partial_content_calls
    assert all(call.get("bump_conversation_activity") is False for call in partial_content_calls)


@pytest.mark.asyncio
async def test_planning_marks_artifact_cancelled_when_consumer_closes_after_initial_delta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class CloseAwareStream:
        def __init__(self, response_format: dict) -> None:
            self.closed = False
            response = _planning_response_payload(
                response_format,
                ["Review current UI", "Ship live plan updates"],
            )
            self._pieces = iter([response[:150], response[150:]])

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return _llm_stream_chunk(next(self._pieces))
            except StopIteration as exc:
                raise StopAsyncIteration from exc

        async def aclose(self) -> None:
            self.closed = True

    class FakeLLMService:
        async def create_chat_completion(self, **kwargs):
            nonlocal stream
            stream = CloseAwareStream(kwargs["response_format"])
            return stream

    def fake_get(*_args, **_kwargs):
        return FakeLLMService()

    stream: CloseAwareStream | None = None
    store = _FakeArtifactStore()

    monkeypatch.setattr(planning.ServiceRegistry, "get", fake_get)
    monkeypatch.setattr(planning.ArtifactService, "get_artifacts_by_conversation", AsyncMock(return_value=[]))
    _patch_planning_artifact_store(monkeypatch, store)

    generator = planning.planning(
        query="Plan the streaming implementation",
        conversation_id="conv-1",
        message_id="msg-1",
    )
    initial_delta = await anext(generator)
    assert initial_delta["type"] == "artifact_result_delta"
    assert initial_delta["content"] == {}
    assert initial_delta["state"]["stream_status"] == "in_progress"

    await generator.aclose()

    store.update_state.assert_awaited()
    assert stream is not None and stream.closed is True
    assert store.artifacts["art_plan_1"].state["stream_status"] == "cancelled"


@pytest.mark.asyncio
async def test_planning_fails_closed_when_final_payload_is_not_a_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeLLMService:
        async def create_chat_completion(self, **kwargs):
            schema = kwargs["response_format"]["json_schema"]["schema"]
            properties = schema["properties"]
            return _llm_stream(
                json.dumps(
                    {
                        "plan_uuid": properties["plan_uuid"]["enum"][0],
                        "version": 1,
                        "original_query": properties["original_query"]["enum"][0],
                        "items": ["Review current UI", "Ship live plan updates"],
                    }
                )
            )

    def fake_get(*_args, **_kwargs):
        return FakeLLMService()

    store = _FakeArtifactStore()

    monkeypatch.setattr(planning.ServiceRegistry, "get", fake_get)
    monkeypatch.setattr(planning.ArtifactService, "get_artifacts_by_conversation", AsyncMock(return_value=[]))
    _patch_planning_artifact_store(monkeypatch, store)

    results = []
    with pytest.raises(ToolError, match="unexpected fields"):
        async for item in planning.planning(
            query="Plan the streaming implementation",
            conversation_id="conv-1",
            message_id="msg-1",
        ):
            results.append(item)

    store.update_state.assert_awaited()
    assert store.artifacts["art_plan_1"].state["stream_status"] == "error"
    result_deltas = [item for item in results if isinstance(item, dict) and item.get("type") == "artifact_result_delta"]
    assert not any(delta.get("state", {}).get("stream_status") == "complete" for delta in result_deltas)
    assert any(delta.get("state", {}).get("stream_status") == "error" for delta in result_deltas)
