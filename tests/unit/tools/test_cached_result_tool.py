from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest

from framework.exceptions import ToolError
from framework.models.executable import EventType
from framework.tools.runtime_context import build_tool_runtime_context
from tools.internal import cached_result as cached_result_module
from tools.internal.cached_result import MAX_CACHE_LOOKUP_ID_CHARS, get_cached_result


@dataclass
class _Artifact:
    id: str
    conversation_id: str
    content: Any


def _runtime(conversation_id: str = "conv_current"):
    return build_tool_runtime_context(call_id="call_cached_result_test", conversation_id=conversation_id)


@pytest.fixture(autouse=True)
def _fast_outbox_wait(monkeypatch):
    """Unit tests should not wait through the production outbox race window."""
    monkeypatch.setattr(cached_result_module, "_OUTBOX_READY_WAIT_SECONDS", 0)


@pytest.mark.asyncio
async def test_get_cached_result_returns_artifact_content_for_current_conversation(monkeypatch):
    async def _get_artifact(artifact_id: str):
        return _Artifact(
            id=artifact_id,
            conversation_id="conv_current",
            content={"summary": "full artifact"},
        )

    monkeypatch.setattr(
        "framework.services.artifact_service.ArtifactService.get_artifact",
        _get_artifact,
    )

    result = await get_cached_result("art_123", runtime=_runtime())

    assert result == {"summary": "full artifact"}


@pytest.mark.asyncio
async def test_get_cached_result_rejects_artifact_from_another_conversation(monkeypatch):
    async def _get_artifact(artifact_id: str):
        return _Artifact(
            id=artifact_id,
            conversation_id="conv_other",
            content={"summary": "private artifact"},
        )

    monkeypatch.setattr(
        "framework.services.artifact_service.ArtifactService.get_artifact",
        _get_artifact,
    )

    with pytest.raises(ToolError, match="not found in this conversation"):
        await get_cached_result("art_123", runtime=_runtime())


@pytest.mark.asyncio
async def test_get_cached_result_rejects_malformed_artifact_content(monkeypatch):
    async def _get_artifact(artifact_id: str):
        return _Artifact(
            id=artifact_id,
            conversation_id="conv_current",
            content="not a content object",
        )

    monkeypatch.setattr(
        "framework.services.artifact_service.ArtifactService.get_artifact",
        _get_artifact,
    )

    with pytest.raises(ToolError, match="invalid content"):
        await get_cached_result("art_123", runtime=_runtime())


@pytest.mark.asyncio
async def test_get_cached_result_framework_rejects_oversized_id_before_body(monkeypatch):
    async def _unexpected_response_lookup(_conversation_id: str, _call_id: str):
        raise AssertionError("execution response lookup should not run for invalid IDs")

    monkeypatch.setattr(
        "tools.internal.cached_result.ConversationService.get_execution_response_by_call_id",
        _unexpected_response_lookup,
    )

    events = [
        event
        async for event in get_cached_result.get().run(
            {"cache_id": "a" * (MAX_CACHE_LOOKUP_ID_CHARS + 1)},
            runtime=_runtime(),
        )
    ]

    error_event = next(event for event in events if event.type == EventType.ERROR)
    assert error_event.content["error_type"] == "ToolValidationError"
    assert "at most 256 characters" in error_event.content["error_message"]


@pytest.mark.asyncio
async def test_get_cached_result_rejects_malformed_result_cache_id_before_lookup(monkeypatch):
    class _Cache:
        async def get(self, *_args, **_kwargs):
            raise AssertionError("cache lookup should not run for malformed cr_ IDs")

    monkeypatch.setattr("tools.internal.cached_result.get_result_cache", lambda: _Cache())

    with pytest.raises(ToolError, match="cr_<12 lowercase hex characters>"):
        await get_cached_result("cr_not-a-cache-id", runtime=_runtime())


@pytest.mark.asyncio
async def test_get_cached_result_rejects_malformed_artifact_id_before_lookup(monkeypatch):
    async def _get_artifact(_artifact_id: str):
        raise AssertionError("artifact lookup should not run for malformed art_ IDs")

    monkeypatch.setattr(
        "framework.services.artifact_service.ArtifactService.get_artifact",
        _get_artifact,
    )

    with pytest.raises(ToolError, match="art_<1-128 URL-safe characters>"):
        await get_cached_result("art_bad/../id", runtime=_runtime())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("part_type", "output_data"),
    [
        ("tool_response", {"rows": [{"id": "one"}]}),
        ("sub_agent_response", {"answer": "full sub-agent response"}),
    ],
)
async def test_get_cached_result_returns_persisted_execution_response_without_request_lookup(
    monkeypatch, part_type, output_data
):
    async def _response(conversation_id: str, call_id: str):
        assert conversation_id == "conv_current"
        assert call_id == "call_persisted"
        return SimpleNamespace(call_id="call_persisted", output_data=output_data, part_type=part_type)

    async def _pending_request(_conversation_id: str, _call_id: str):
        raise AssertionError("request lookup should not run after the response row exists")

    monkeypatch.setattr(
        "tools.internal.cached_result.ConversationService.get_execution_response_by_call_id",
        _response,
    )
    monkeypatch.setattr(
        "tools.internal.cached_result.ConversationService.get_execution_request_by_call_id",
        _pending_request,
    )

    assert await get_cached_result("call_persisted", runtime=_runtime()) == output_data


@pytest.mark.parametrize(
    ("part_type", "expected_source"),
    [
        ("tool_response", "tool_response"),
        ("sub_agent_response", "sub_agent_response"),
    ],
)
@pytest.mark.asyncio
async def test_get_cached_result_returns_retry_signal_for_response_without_output(
    monkeypatch, part_type, expected_source
):
    async def _response(conversation_id: str, call_id: str):
        assert conversation_id == "conv_current"
        assert call_id == "call_without_output"
        return SimpleNamespace(call_id="call_without_output", output_data=None, part_type=part_type)

    async def _pending_request(_conversation_id: str, _call_id: str):
        raise AssertionError("request lookup should not run after the response row exists")

    monkeypatch.setattr(
        "tools.internal.cached_result.ConversationService.get_execution_response_by_call_id",
        _response,
    )
    monkeypatch.setattr(
        "tools.internal.cached_result.ConversationService.get_execution_request_by_call_id",
        _pending_request,
    )

    result = await get_cached_result("call_without_output", runtime=_runtime())

    assert result["error_type"] == "ToolResultNotReady"
    assert result["retryable"] is True
    assert result["reason"] == "not_persisted"
    assert result["source"] == expected_source
    assert result["tool_call_id"] == "call_without_output"


@pytest.mark.asyncio
async def test_get_cached_result_rejects_unknown_persisted_response_part_type(monkeypatch):
    async def _response(conversation_id: str, call_id: str):
        assert conversation_id == "conv_current"
        assert call_id == "call_persisted_unknown"
        return SimpleNamespace(call_id="call_persisted_unknown", output_data={"answer": "nope"}, part_type="agent_text")

    async def _pending_request(_conversation_id: str, _call_id: str):
        raise AssertionError("request lookup should not run after the response row exists")

    monkeypatch.setattr(
        "tools.internal.cached_result.ConversationService.get_execution_response_by_call_id",
        _response,
    )
    monkeypatch.setattr(
        "tools.internal.cached_result.ConversationService.get_execution_request_by_call_id",
        _pending_request,
    )

    with pytest.raises(ToolError, match="Unsupported execution response part_type"):
        await get_cached_result("call_persisted_unknown", runtime=_runtime())


@pytest.mark.asyncio
async def test_get_cached_result_returns_retry_signal_when_live_hint_races_response_persistence(monkeypatch):
    """A live retrieval hint can arrive before the async response outbox applies."""

    async def _missing_response(conversation_id: str, call_id: str):
        assert conversation_id == "conv_current"
        assert call_id == "call_pending"
        return None

    async def _pending_request(conversation_id: str, call_id: str):
        assert conversation_id == "conv_current"
        assert call_id == "call_pending"
        return SimpleNamespace(call_id="call_pending", part_type="tool_request", status="completed")

    monkeypatch.setattr(
        "tools.internal.cached_result.ConversationService.get_execution_response_by_call_id",
        _missing_response,
    )
    monkeypatch.setattr(
        "tools.internal.cached_result.ConversationService.get_execution_request_by_call_id",
        _pending_request,
    )

    result = await get_cached_result("call_pending", runtime=_runtime())

    assert result == {
        "error_message": (
            "Result for tool_call_id 'call_pending' has not been persisted yet. "
            "Retry this get_cached_result call with that same ID."
        ),
        "error_type": "ToolResultNotReady",
        "retryable": True,
        "source": "tool_response",
        "tool_call_id": "call_pending",
        "reason": "not_persisted",
    }


@pytest.mark.asyncio
async def test_get_cached_result_retry_uses_requested_tool_call_id_when_pending_request_has_no_call_id(monkeypatch):
    async def _missing_response(conversation_id: str, call_id: str):
        assert conversation_id == "conv_current"
        assert call_id == "call_pending_without_row_call_id"
        return None

    async def _pending_request(conversation_id: str, call_id: str):
        assert conversation_id == "conv_current"
        assert call_id == "call_pending_without_row_call_id"
        return SimpleNamespace(part_type="tool_request", status="completed")

    monkeypatch.setattr(
        "tools.internal.cached_result.ConversationService.get_execution_response_by_call_id",
        _missing_response,
    )
    monkeypatch.setattr(
        "tools.internal.cached_result.ConversationService.get_execution_request_by_call_id",
        _pending_request,
    )

    result = await get_cached_result("call_pending_without_row_call_id", runtime=_runtime())

    assert result["error_type"] == "ToolResultNotReady"
    assert result["retryable"] is True
    assert result["source"] == "tool_response"
    assert result["tool_call_id"] == "call_pending_without_row_call_id"
    assert "call_pending_without_row_call_id" in result["error_message"]


@pytest.mark.asyncio
async def test_get_cached_result_returns_sub_agent_retry_source_for_pending_sub_agent_response(monkeypatch):
    async def _missing_response(conversation_id: str, call_id: str):
        assert conversation_id == "conv_current"
        assert call_id == "call_pending_sub_agent"
        return None

    async def _pending_request(conversation_id: str, call_id: str):
        assert conversation_id == "conv_current"
        assert call_id == "call_pending_sub_agent"
        return SimpleNamespace(call_id="call_pending_sub_agent", part_type="sub_agent_request", status="completed")

    monkeypatch.setattr(
        "tools.internal.cached_result.ConversationService.get_execution_response_by_call_id",
        _missing_response,
    )
    monkeypatch.setattr(
        "tools.internal.cached_result.ConversationService.get_execution_request_by_call_id",
        _pending_request,
    )

    result = await get_cached_result("call_pending_sub_agent", runtime=_runtime())

    assert result["error_type"] == "ToolResultNotReady"
    assert result["retryable"] is True
    assert result["source"] == "sub_agent_response"
    assert result["tool_call_id"] == "call_pending_sub_agent"


@pytest.mark.asyncio
async def test_get_cached_result_rejects_unknown_pending_request_part_type(monkeypatch):
    async def _missing_response(conversation_id: str, call_id: str):
        assert conversation_id == "conv_current"
        assert call_id == "call_pending_unknown"
        return None

    async def _pending_request(conversation_id: str, call_id: str):
        assert conversation_id == "conv_current"
        assert call_id == "call_pending_unknown"
        return SimpleNamespace(call_id="call_pending_unknown", part_type="agent_text")

    monkeypatch.setattr(
        "tools.internal.cached_result.ConversationService.get_execution_response_by_call_id",
        _missing_response,
    )
    monkeypatch.setattr(
        "tools.internal.cached_result.ConversationService.get_execution_request_by_call_id",
        _pending_request,
    )

    with pytest.raises(ToolError, match="Unsupported execution request part_type"):
        await get_cached_result("call_pending_unknown", runtime=_runtime())


@pytest.mark.asyncio
async def test_get_cached_result_rejects_unknown_tool_call_id(monkeypatch):
    async def _missing_response(_conversation_id: str, _call_id: str):
        return None

    async def _missing_request(_conversation_id: str, _call_id: str):
        return None

    monkeypatch.setattr(
        "tools.internal.cached_result.ConversationService.get_execution_response_by_call_id",
        _missing_response,
    )
    monkeypatch.setattr(
        "tools.internal.cached_result.ConversationService.get_execution_request_by_call_id",
        _missing_request,
    )

    with pytest.raises(ToolError, match="call_does_not_exist"):
        await get_cached_result("call_does_not_exist", runtime=_runtime())


@pytest.mark.asyncio
async def test_get_cached_result_still_running_fails_loudly(monkeypatch):
    """Same-batch hydrate of an in-flight sibling is misuse — hard error, not soft NotReady."""

    response_lookups = {"count": 0}

    async def _missing_response(_conversation_id: str, _call_id: str):
        response_lookups["count"] += 1
        return None

    async def _running_request(conversation_id: str, call_id: str):
        assert conversation_id == "conv_current"
        assert call_id == "call_inflight"
        return SimpleNamespace(call_id="call_inflight", part_type="tool_request", status="running")

    monkeypatch.setattr(
        "tools.internal.cached_result.ConversationService.get_execution_response_by_call_id",
        _missing_response,
    )
    monkeypatch.setattr(
        "tools.internal.cached_result.ConversationService.get_execution_request_by_call_id",
        _running_request,
    )

    with pytest.raises(ToolError, match="still running"):
        await get_cached_result("call_inflight", runtime=_runtime())

    assert response_lookups["count"] == 1  # no outbox poll loop


@pytest.mark.asyncio
async def test_get_cached_result_unknown_request_status_skips_outbox_wait(monkeypatch):
    response_lookups = {"count": 0}

    async def _missing_response(_conversation_id: str, _call_id: str):
        response_lookups["count"] += 1
        return None

    async def _unknown_status_request(_conversation_id: str, _call_id: str):
        return SimpleNamespace(call_id="call_unknown_status", part_type="tool_request", status=None)

    monkeypatch.setattr(
        "tools.internal.cached_result.ConversationService.get_execution_response_by_call_id",
        _missing_response,
    )
    monkeypatch.setattr(
        "tools.internal.cached_result.ConversationService.get_execution_request_by_call_id",
        _unknown_status_request,
    )

    result = await get_cached_result("call_unknown_status", runtime=_runtime())

    assert result["error_type"] == "ToolResultNotReady"
    assert result["reason"] == "not_persisted"
    assert response_lookups["count"] == 1


@pytest.mark.asyncio
async def test_get_cached_result_null_output_response_does_not_wait(monkeypatch):
    """A response row with null output is not an outbox race — return NotReady immediately."""

    response_lookups = {"count": 0}

    async def _null_output_response(_conversation_id: str, _call_id: str):
        response_lookups["count"] += 1
        return SimpleNamespace(
            call_id="call_null_output",
            part_type="tool_response",
            output_data=None,
        )

    monkeypatch.setattr(cached_result_module, "_OUTBOX_READY_WAIT_SECONDS", 1.0)
    monkeypatch.setattr(
        "tools.internal.cached_result.ConversationService.get_execution_response_by_call_id",
        _null_output_response,
    )

    result = await get_cached_result("call_null_output", runtime=_runtime())

    assert result["error_type"] == "ToolResultNotReady"
    assert result["reason"] == "not_persisted"
    assert response_lookups["count"] == 1


@pytest.mark.asyncio
async def test_get_cached_result_rechecks_outbox_when_terminal_request_lacks_response(monkeypatch):
    lookups = {"count": 0}

    async def _response(_conversation_id: str, _call_id: str):
        lookups["count"] += 1
        if lookups["count"] < 2:
            return None
        return SimpleNamespace(
            call_id="call_outbox",
            part_type="tool_response",
            output_data={"rows": [1]},
        )

    async def _completed_request(_conversation_id: str, _call_id: str):
        return SimpleNamespace(call_id="call_outbox", part_type="tool_request", status="completed")

    async def _capture_cursor(_conversation_id: str):
        return object()

    monkeypatch.setattr(cached_result_module, "_OUTBOX_READY_WAIT_SECONDS", 1.0)
    monkeypatch.setattr(cached_result_module, "capture_conversation_stream_wake_cursor", _capture_cursor)
    monkeypatch.setattr(
        "tools.internal.cached_result.ConversationService.get_execution_response_by_call_id",
        _response,
    )
    monkeypatch.setattr(
        "tools.internal.cached_result.ConversationService.get_execution_request_by_call_id",
        _completed_request,
    )

    result = await get_cached_result("call_outbox", runtime=_runtime())

    assert result == {"rows": [1]}
    assert lookups["count"] == 2


@pytest.mark.asyncio
async def test_get_cached_result_waits_for_conversation_change_instead_of_polling(monkeypatch):
    lookups = {"count": 0}
    waits = {"count": 0}

    async def _response(_conversation_id: str, _call_id: str):
        lookups["count"] += 1
        if lookups["count"] < 3:
            return None
        return SimpleNamespace(
            call_id="call_outbox",
            part_type="tool_response",
            output_data={"rows": [1]},
        )

    async def _completed_request(_conversation_id: str, _call_id: str):
        return SimpleNamespace(call_id="call_outbox", part_type="tool_request", status="completed")

    async def _capture_cursor(_conversation_id: str):
        return object()

    async def _wait_for_change(_cursor, *, timeout_seconds: float):
        assert timeout_seconds > 0
        waits["count"] += 1
        return True

    monkeypatch.setattr(cached_result_module, "_OUTBOX_READY_WAIT_SECONDS", 1.0)
    monkeypatch.setattr(cached_result_module, "capture_conversation_stream_wake_cursor", _capture_cursor)
    monkeypatch.setattr(cached_result_module, "wait_for_conversation_stream_change", _wait_for_change)
    monkeypatch.setattr(
        "tools.internal.cached_result.ConversationService.get_execution_response_by_call_id",
        _response,
    )
    monkeypatch.setattr(
        "tools.internal.cached_result.ConversationService.get_execution_request_by_call_id",
        _completed_request,
    )

    result = await get_cached_result("call_outbox", runtime=_runtime())

    assert result == {"rows": [1]}
    assert waits["count"] == 1
    assert lookups["count"] == 3


@pytest.mark.asyncio
async def test_get_cached_result_rejects_offset_limit_kwargs_before_lookup(monkeypatch):
    class _Cache:
        async def get(self, *_args, **_kwargs):
            raise AssertionError("cache lookup should not run for unknown arguments")

    monkeypatch.setattr("tools.internal.cached_result.get_result_cache", lambda: _Cache())

    events = [
        event
        async for event in get_cached_result.get().run(
            {"cache_id": "cr_123456abcdef", "offset": 10, "limit": 25},
            runtime=_runtime(),
        )
    ]

    error_event = next(event for event in events if event.type == EventType.ERROR)
    assert error_event.content["error_type"] == "ToolValidationError"
    assert "Unknown parameter 'offset'" in error_event.content["error_message"]
