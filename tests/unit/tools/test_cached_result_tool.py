from dataclasses import dataclass
from typing import Any

import pytest

from agentflow_core.database.base import ConversationPartData
from agentflow_core.exceptions import ToolError
from agentflow_core.first_party.builtins import cached_result as cached_result_module
from agentflow_core.first_party.builtins.cached_result import (
    MAX_CACHE_LOOKUP_ID_CHARS,
    MAX_RESULT_PATH_CHARS,
    get_cached_result,
)
from agentflow_core.models.executable import EventType
from agentflow_core.tools.runtime_context import build_tool_runtime_context


@dataclass
class _Artifact:
    id: str
    conversation_id: str
    content: Any


def _runtime(conversation_id: str = "conv_current", history: list[dict[str, Any]] | None = None):
    return build_tool_runtime_context(
        call_id="call_cached_result_test",
        conversation_id=conversation_id,
        conversation_history=history,
        result_model="anthropic/claude-sonnet-4-5",
        result_budget_tokens=20_000,
    )


def _active_eviction_history(call_id: str) -> list[dict[str, Any]]:
    return [
        {
            "role": "tool",
            "name": "heavy_tool",
            "tool_call_id": call_id,
            "content": f"[Evicted heavy_tool result. To re-fetch, call get_cached_result with cache_id='{call_id}'.]",
        }
    ]


def _capture_refetch_metrics(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[str] | None, dict[str, object]]]:
    calls: list[tuple[str, list[str] | None, dict[str, object]]] = []
    monkeypatch.setattr(
        cached_result_module,
        "safe_increment",
        lambda metric, tags=None, **kwargs: calls.append((metric, tags, kwargs)),
        raising=False,
    )
    return calls


def _install_resolved_payload(monkeypatch, *, cache_id: str, payload: dict[str, Any]) -> None:
    if cache_id.startswith("cr_"):

        async def _sources(conversation_id: str, requested_cache_id: str):
            assert conversation_id == "conv_current"
            assert requested_cache_id == cache_id
            part = ConversationPartData(
                conversation_id=conversation_id,
                id="part_cached_source",
                seq=1,
                status="completed",
                tool_name="search_records",
                call_id="call_cached_source",
                output_data=payload,
                part_type="tool_response",
                extra_metadata={"cached_tool_result": {"cache_id": cache_id}},
            )
            return cached_result_module.CachedToolResult(part, payload, "search_records")

        # These cases own paging/model projection; real PostgreSQL owns source
        # identity, expiration, revocation and execution authorization.
        monkeypatch.setattr(cached_result_module, "read_cached_tool_result", _sources)
        return

    if cache_id.startswith("art_"):

        async def _get_artifact(requested_artifact_id: str):
            assert requested_artifact_id == cache_id
            return _Artifact(
                id=cache_id,
                conversation_id="conv_current",
                content=payload,
            )

        monkeypatch.setattr(
            "agentflow_core.artifacts.artifact_service.ArtifactService.get_artifact",
            _get_artifact,
        )
        return

    async def _response(conversation_id: str, call_id: str):
        assert conversation_id == "conv_current"
        assert call_id == cache_id
        return ConversationPartData(
            conversation_id="conv_current",
            id=cache_id,
            seq=1,
            status="completed",
            tool_name="search_records",
            call_id=cache_id,
            output_data=payload,
            part_type="tool_response",
        )

    monkeypatch.setattr(
        "agentflow_core.first_party.builtins.cached_result.ConversationService.get_execution_response_by_call_id",
        _response,
    )


def _assert_not_ready(error: ToolError, *, source: str, tool_call_id: str) -> None:
    assert error.error_type == "ToolResultNotReady"
    assert error.is_retryable is True
    assert error.details == {
        "source": source,
        "tool_call_id": tool_call_id,
    }
    assert tool_call_id in error.message


@pytest.fixture(autouse=True)
def _fast_outbox_wait(monkeypatch):
    """Unit tests should not wait through the production outbox race window."""
    monkeypatch.setattr(cached_result_module, "OUTBOX_READY_WAIT_SECONDS", 0)

    # These paging/serialization cases supply synthetic response rows. The
    # real registered-tool authority/privacy path is covered with PostgreSQL.
    async def authorized_fixture_row(_part, _runtime):
        return None

    monkeypatch.setattr(cached_result_module, "require_execution_result_access", authorized_fixture_row)


async def test_get_cached_result_returns_artifact_content_for_current_conversation(monkeypatch):
    async def _get_artifact(artifact_id: str):
        return _Artifact(
            id=artifact_id,
            conversation_id="conv_current",
            content={"summary": "full artifact"},
        )

    monkeypatch.setattr(
        "agentflow_core.artifacts.artifact_service.ArtifactService.get_artifact",
        _get_artifact,
    )

    result = await get_cached_result("art_123", runtime=_runtime())

    assert result == {"summary": "full artifact"}


@pytest.mark.parametrize("cache_id", ["cr_123456abcdef", "art_123", "call_persisted"])
async def test_get_cached_result_returns_complete_fitting_payload_for_every_source_class(monkeypatch, cache_id):
    payload = {"rows": [{"id": "one"}, {"id": "two"}], "total": 2}
    _install_resolved_payload(monkeypatch, cache_id=cache_id, payload=payload)

    assert await get_cached_result(cache_id, runtime=_runtime()) == payload


def _install_refetch_failure(monkeypatch, outcome: str) -> None:
    """Make the resolve step fail in the way that maps to *outcome*."""
    if outcome == "not_ready":

        async def _response(_conversation_id: str, _call_id: str):
            return ConversationPartData(
                conversation_id="conv_current",
                id="call_refetch",
                seq=1,
                status="completed",
                tool_name="search_records",
                call_id="call_refetch",
                output_data=None,
                part_type="tool_response",
            )

        monkeypatch.setattr(
            "agentflow_core.first_party.builtins.cached_result.ConversationService.get_execution_response_by_call_id",
            _response,
        )
        return
    if outcome == "not_found":

        async def _missing(_conversation_id: str, _call_id: str):
            return None

        monkeypatch.setattr(
            "agentflow_core.first_party.builtins.cached_result.ConversationService.get_execution_request_by_call_id",
            _missing,
        )
        monkeypatch.setattr(
            "agentflow_core.first_party.builtins.cached_result.ConversationService.get_execution_response_by_call_id",
            _missing,
        )
        return

    async def _error(_conversation_id: str, _call_id: str):
        raise RuntimeError("lookup failed")

    monkeypatch.setattr(
        "agentflow_core.first_party.builtins.cached_result.ConversationService.get_execution_response_by_call_id",
        _error,
    )


@pytest.mark.parametrize(
    ("outcome", "expected_error"),
    [
        ("not_ready", ToolError),
        ("not_found", ToolError),
        ("error", RuntimeError),
    ],
)
async def test_active_eviction_refetch_failure_reports_its_outcome_and_propagates(monkeypatch, outcome, expected_error):
    """Every refetch failure keeps raising, and says which kind it was.

    The failure classification is what makes the ledger's refetch counter
    readable; the `raise` after it is what keeps a provider fault from being
    swallowed into a silent miss.
    """
    _install_refetch_failure(monkeypatch, outcome)
    calls = _capture_refetch_metrics(monkeypatch)

    with pytest.raises(expected_error):
        await get_cached_result(
            "call_refetch",
            runtime=_runtime(history=_active_eviction_history("call_refetch")),
        )

    assert [tags[1] for _metric, tags, _kwargs in calls] == [f"outcome:{outcome}"]


async def test_metrics_failure_never_changes_successful_refetch(monkeypatch):
    _install_resolved_payload(monkeypatch, cache_id="call_metrics_down", payload={"rows": [1]})

    def _metrics_failure(*_args, **_kwargs):
        raise RuntimeError("metrics unavailable")

    monkeypatch.setattr("agentflow_core.observability.metrics.MetricsClient.get", _metrics_failure)

    assert await get_cached_result(
        "call_metrics_down",
        runtime=_runtime(history=_active_eviction_history("call_metrics_down")),
    ) == {"rows": [1]}


async def test_get_cached_result_rejects_artifact_from_another_conversation(monkeypatch):
    async def _get_artifact(artifact_id: str):
        return _Artifact(
            id=artifact_id,
            conversation_id="conv_other",
            content={"summary": "private artifact"},
        )

    monkeypatch.setattr(
        "agentflow_core.artifacts.artifact_service.ArtifactService.get_artifact",
        _get_artifact,
    )

    with pytest.raises(ToolError, match="not found in this conversation"):
        await get_cached_result("art_123", runtime=_runtime())


async def test_get_cached_result_rejects_malformed_artifact_content(monkeypatch):
    async def _get_artifact(artifact_id: str):
        return _Artifact(
            id=artifact_id,
            conversation_id="conv_current",
            content="not a content object",
        )

    monkeypatch.setattr(
        "agentflow_core.artifacts.artifact_service.ArtifactService.get_artifact",
        _get_artifact,
    )

    with pytest.raises(ToolError, match="invalid content"):
        await get_cached_result("art_123", runtime=_runtime())


@pytest.mark.parametrize(
    ("arguments", "error_message"),
    [
        ({"cache_id": "a" * (MAX_CACHE_LOOKUP_ID_CHARS + 1)}, "at most 256 characters"),
        ({"cache_id": "call_persisted", "path": "a" * (MAX_RESULT_PATH_CHARS + 1)}, "at most 1024 characters"),
        *[({"cache_id": "call_persisted", "path_indices": [index]}, "path_indices") for index in [-1, True, 1.5, "0"]],
    ],
    ids=["cache-id", "result-path", "negative-index", "boolean-index", "fractional-index", "string-index"],
)
async def test_get_cached_result_framework_rejects_invalid_input_before_body(monkeypatch, arguments, error_message):
    async def _unexpected_response_lookup(_conversation_id: str, _call_id: str):
        raise AssertionError("execution response lookup should not run for invalid IDs")

    monkeypatch.setattr(
        "agentflow_core.first_party.builtins.cached_result.ConversationService.get_execution_response_by_call_id",
        _unexpected_response_lookup,
    )

    events = [
        event
        async for event in get_cached_result.get().run(
            arguments,
            runtime=_runtime(),
        )
    ]

    error_event = next(event for event in events if event.type == EventType.ERROR)
    assert error_event.content["error_type"] == "ToolValidationError"
    assert error_message in error_event.content["error_message"]


async def test_get_cached_result_rejects_malformed_result_cache_id_before_lookup(monkeypatch):
    class _Cache:
        async def get(self, *_args, **_kwargs):
            raise AssertionError("cache lookup should not run for malformed cr_ IDs")

    monkeypatch.setattr("agentflow_core.first_party.builtins.cached_result.get_result_cache", lambda: _Cache())

    with pytest.raises(ToolError, match="cr_<12 lowercase hex characters>"):
        await get_cached_result("cr_not-a-cache-id", runtime=_runtime())


async def test_get_cached_result_rejects_malformed_artifact_id_before_lookup(monkeypatch):
    async def _get_artifact(_artifact_id: str):
        raise AssertionError("artifact lookup should not run for malformed art_ IDs")

    monkeypatch.setattr(
        "agentflow_core.artifacts.artifact_service.ArtifactService.get_artifact",
        _get_artifact,
    )

    with pytest.raises(ToolError, match="art_<1-128 URL-safe characters>"):
        await get_cached_result("art_bad/../id", runtime=_runtime())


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
        return ConversationPartData(
            conversation_id="conv_current",
            id="call_persisted",
            seq=1,
            status="completed",
            tool_name="search_records",
            call_id="call_persisted",
            output_data=output_data,
            part_type=part_type,
        )

    async def _pending_request(_conversation_id: str, _call_id: str):
        raise AssertionError("request lookup should not run after the response row exists")

    monkeypatch.setattr(
        "agentflow_core.first_party.builtins.cached_result.ConversationService.get_execution_response_by_call_id",
        _response,
    )
    monkeypatch.setattr(
        "agentflow_core.first_party.builtins.cached_result.ConversationService.get_execution_request_by_call_id",
        _pending_request,
    )

    assert await get_cached_result("call_persisted", runtime=_runtime()) == output_data


async def test_refetching_a_knowledge_base_search_returns_the_model_view(monkeypatch):
    """Rehydrating an evicted search gives the model what the live tool message gave it,
    not the full UI result with scores, paths and internal identifiers."""
    search_result = {
        "results": [
            {
                "kb_id": "kb-1",
                "kb_name": "Docs",
                "score": 0.4,
                "chunk": {
                    "id": "kb-1:doc-1:0",
                    "content": "answer",
                    "chunk_index": 0,
                    "citation_id": "kb-1:kb-1:doc-1:0:0",
                    "source": "kb://kb-1/doc-1",
                    "source_file": "/tmp/ingest/guide.md",
                    "metadata": {"file_name": "guide.md", "kb_cache_fingerprint": "abc"},
                },
            }
        ],
        "total_results": 1,
        "search_metadata": {"truncated": False, "errors": None, "query": "answer"},
    }

    async def _response(_conversation_id: str, _call_id: str):
        return ConversationPartData(
            conversation_id="conv_current",
            id="call_search",
            seq=1,
            status="completed",
            tool_name="retrieval",
            call_id="call_search",
            output_data=search_result,
            part_type="tool_response",
        )

    monkeypatch.setattr(
        "agentflow_core.first_party.builtins.cached_result.ConversationService.get_execution_response_by_call_id",
        _response,
    )

    assert await get_cached_result("call_search", runtime=_runtime()) == {
        "results": [
            {
                "source": "kb://kb-1/doc-1",
                "chunks": [
                    {"content": "answer", "chunk_index": 0, "citation_id": "kb-1:kb-1:doc-1:0:0", "matched": True}
                ],
            }
        ],
        "documents": {"kb://kb-1/doc-1": {"kb_name": "Docs", "file_name": "guide.md"}},
        "truncated": False,
    }


async def test_refetching_a_failed_knowledge_base_search_returns_its_error(monkeypatch):
    error_payload = {"error_message": "Retrieval failed: timeout", "error_type": "RETRIEVAL_TIMEOUT", "retryable": True}

    async def _response(_conversation_id: str, _call_id: str):
        return ConversationPartData(
            conversation_id="conv_current",
            id="call_search",
            seq=1,
            status="failed",
            tool_name="retrieval",
            call_id="call_search",
            output_data=error_payload,
            part_type="tool_response",
        )

    monkeypatch.setattr(
        "agentflow_core.first_party.builtins.cached_result.ConversationService.get_execution_response_by_call_id",
        _response,
    )

    assert await get_cached_result("call_search", runtime=_runtime()) == error_payload


@pytest.mark.parametrize(
    ("part_type", "expected_source"),
    [
        ("tool_response", "tool_response"),
        ("sub_agent_response", "sub_agent_response"),
    ],
)
async def test_get_cached_result_raises_retryable_error_for_response_without_output(
    monkeypatch, part_type, expected_source
):
    async def _response(conversation_id: str, call_id: str):
        assert conversation_id == "conv_current"
        assert call_id == "call_without_output"
        return ConversationPartData(
            conversation_id="conv_current",
            id="call_without_output",
            seq=1,
            tool_name="search_records",
            call_id="call_without_output",
            output_data=None,
            part_type=part_type,
        )

    async def _pending_request(_conversation_id: str, _call_id: str):
        raise AssertionError("request lookup should not run after the response row exists")

    monkeypatch.setattr(
        "agentflow_core.first_party.builtins.cached_result.ConversationService.get_execution_response_by_call_id",
        _response,
    )
    monkeypatch.setattr(
        "agentflow_core.first_party.builtins.cached_result.ConversationService.get_execution_request_by_call_id",
        _pending_request,
    )

    with pytest.raises(ToolError) as exc_info:
        await get_cached_result("call_without_output", runtime=_runtime())

    _assert_not_ready(
        exc_info.value,
        source=expected_source,
        tool_call_id="call_without_output",
    )


async def test_get_cached_result_exposes_not_ready_through_the_tool_error_envelope(monkeypatch):
    async def _response(_conversation_id: str, _call_id: str):
        return ConversationPartData(
            conversation_id="conv_current",
            id="call_without_output",
            seq=1,
            status="completed",
            tool_name="search_records",
            call_id="call_without_output",
            output_data=None,
            part_type="tool_response",
        )

    monkeypatch.setattr(
        "agentflow_core.first_party.builtins.cached_result.ConversationService.get_execution_response_by_call_id",
        _response,
    )

    events = [
        event
        async for event in get_cached_result.get().run(
            {"cache_id": "call_without_output"},
            runtime=_runtime(),
        )
    ]

    error_event = next(event for event in events if event.type == EventType.ERROR)
    assert error_event.content["error_type"] == "ToolResultNotReady"
    assert error_event.content["retryable"] is True
    assert error_event.content["error_info"]["details"] == {
        "source": "tool_response",
        "tool_call_id": "call_without_output",
    }


async def test_get_cached_result_rejects_unknown_persisted_response_part_type(monkeypatch):
    async def _response(conversation_id: str, call_id: str):
        assert conversation_id == "conv_current"
        assert call_id == "call_persisted_unknown"
        return ConversationPartData(
            conversation_id="conv_current",
            id="call_persisted_unknown",
            seq=1,
            tool_name="search_records",
            call_id="call_persisted_unknown",
            output_data={"answer": "nope"},
            part_type="agent_text",
        )

    async def _pending_request(_conversation_id: str, _call_id: str):
        raise AssertionError("request lookup should not run after the response row exists")

    monkeypatch.setattr(
        "agentflow_core.first_party.builtins.cached_result.ConversationService.get_execution_response_by_call_id",
        _response,
    )
    monkeypatch.setattr(
        "agentflow_core.first_party.builtins.cached_result.ConversationService.get_execution_request_by_call_id",
        _pending_request,
    )

    with pytest.raises(ToolError, match="Unsupported execution response part_type"):
        await get_cached_result("call_persisted_unknown", runtime=_runtime())


@pytest.mark.parametrize(
    ("request_part_type", "expected_source"),
    [
        ("tool_request", "tool_response"),
        ("sub_agent_request", "sub_agent_response"),
    ],
)
async def test_get_cached_result_raises_retryable_error_when_live_hint_races_response_persistence(
    monkeypatch,
    request_part_type,
    expected_source,
):
    """A live retrieval hint can arrive before the async response outbox applies."""
    monkeypatch.setenv("TENANT", "tenant_a")

    async def _missing_response(conversation_id: str, call_id: str):
        assert conversation_id == "conv_current"
        assert call_id == "call_pending"
        return None

    async def _pending_request(conversation_id: str, call_id: str):
        assert conversation_id == "conv_current"
        assert call_id == "call_pending"
        return ConversationPartData(
            conversation_id="conv_current",
            id="call_pending",
            seq=1,
            tool_name="search_records",
            call_id="call_pending",
            part_type=request_part_type,
            status="completed",
        )

    monkeypatch.setattr(
        "agentflow_core.first_party.builtins.cached_result.ConversationService.get_execution_response_by_call_id",
        _missing_response,
    )
    monkeypatch.setattr(
        "agentflow_core.first_party.builtins.cached_result.ConversationService.get_execution_request_by_call_id",
        _pending_request,
    )

    with pytest.raises(ToolError) as exc_info:
        await get_cached_result("call_pending", runtime=_runtime())

    _assert_not_ready(
        exc_info.value,
        source=expected_source,
        tool_call_id="call_pending",
    )


async def test_get_cached_result_rejects_unknown_pending_request_part_type(monkeypatch):
    async def _missing_response(conversation_id: str, call_id: str):
        assert conversation_id == "conv_current"
        assert call_id == "call_pending_unknown"
        return None

    async def _pending_request(conversation_id: str, call_id: str):
        assert conversation_id == "conv_current"
        assert call_id == "call_pending_unknown"
        return ConversationPartData(
            conversation_id="conv_current",
            id="call_pending_unknown",
            seq=1,
            tool_name="search_records",
            call_id="call_pending_unknown",
            part_type="agent_text",
        )

    monkeypatch.setattr(
        "agentflow_core.first_party.builtins.cached_result.ConversationService.get_execution_response_by_call_id",
        _missing_response,
    )
    monkeypatch.setattr(
        "agentflow_core.first_party.builtins.cached_result.ConversationService.get_execution_request_by_call_id",
        _pending_request,
    )

    with pytest.raises(ToolError, match="Unsupported execution request part_type"):
        await get_cached_result("call_pending_unknown", runtime=_runtime())


@pytest.mark.parametrize("cache_id", ["cr_123456abcdef", "call_does_not_exist"])
async def test_get_cached_result_miss_recovery_does_not_blindly_replay_original_operation(monkeypatch, cache_id):
    """A missing cached result must preserve safe recovery guidance for every source class."""
    if cache_id.startswith("cr_"):

        async def _missing_ref(_conversation_id: str, _cache_id: str):
            return None

        monkeypatch.setattr(cached_result_module, "read_cached_tool_result", _missing_ref)
    else:

        async def _missing(_conversation_id: str, _call_id: str):
            return None

        monkeypatch.setattr(cached_result_module.ConversationService, "get_execution_response_by_call_id", _missing)
        monkeypatch.setattr(cached_result_module.ConversationService, "get_execution_request_by_call_id", _missing)

    with pytest.raises(ToolError) as exc_info:
        await get_cached_result(cache_id, runtime=_runtime())

    error = exc_info.value
    assert cache_id in error.message
    assert error.error_type == "CachedResultNotFound"
    assert error.is_retryable is None
    assert error.tool_name == "get_cached_result"
    assert "durable state or request a narrower derived result." in error.message
    assert (
        "Do not replay the original operation unless it is separately known to be read-only or idempotent."
        in error.message
    )
    assert "re-run the original tool" not in error.message.lower()


async def test_get_cached_result_running_request_raises_not_ready_without_waiting(monkeypatch):
    response_lookups = {"count": 0}

    async def _missing_response(_conversation_id: str, _call_id: str):
        response_lookups["count"] += 1
        return None

    async def _running_request(conversation_id: str, call_id: str):
        assert conversation_id == "conv_current"
        assert call_id == "call_inflight"
        return ConversationPartData(
            conversation_id="conv_current",
            id="call_inflight",
            seq=1,
            tool_name="search_records",
            call_id="call_inflight",
            part_type="tool_request",
            status="running",
        )

    monkeypatch.setattr(
        "agentflow_core.first_party.builtins.cached_result.ConversationService.get_execution_response_by_call_id",
        _missing_response,
    )
    monkeypatch.setattr(
        "agentflow_core.first_party.builtins.cached_result.ConversationService.get_execution_request_by_call_id",
        _running_request,
    )

    with pytest.raises(ToolError) as exc_info:
        await get_cached_result("call_inflight", runtime=_runtime())

    _assert_not_ready(
        exc_info.value,
        source="tool_response",
        tool_call_id="call_inflight",
    )
    assert response_lookups["count"] == 1


async def test_get_cached_result_unknown_request_status_raises_not_ready_without_waiting(monkeypatch):
    response_lookups = {"count": 0}

    async def _missing_response(_conversation_id: str, _call_id: str):
        response_lookups["count"] += 1
        return None

    async def _unknown_status_request(_conversation_id: str, _call_id: str):
        return ConversationPartData(
            conversation_id="conv_current",
            id="call_unknown_status",
            seq=1,
            tool_name="search_records",
            call_id="call_unknown_status",
            part_type="tool_request",
            status=None,
        )

    monkeypatch.setattr(
        "agentflow_core.first_party.builtins.cached_result.ConversationService.get_execution_response_by_call_id",
        _missing_response,
    )
    monkeypatch.setattr(
        "agentflow_core.first_party.builtins.cached_result.ConversationService.get_execution_request_by_call_id",
        _unknown_status_request,
    )

    with pytest.raises(ToolError) as exc_info:
        await get_cached_result("call_unknown_status", runtime=_runtime())

    _assert_not_ready(
        exc_info.value,
        source="tool_response",
        tool_call_id="call_unknown_status",
    )
    assert response_lookups["count"] == 1


async def test_get_cached_result_rechecks_outbox_when_terminal_request_lacks_response(monkeypatch):
    lookups = {"count": 0}

    async def _response(_conversation_id: str, _call_id: str):
        lookups["count"] += 1
        if lookups["count"] < 2:
            return None
        return ConversationPartData(
            conversation_id="conv_current",
            id="call_outbox",
            seq=1,
            status="completed",
            tool_name="search_records",
            call_id="call_outbox",
            part_type="tool_response",
            output_data={"rows": [1]},
        )

    async def _completed_request(_conversation_id: str, _call_id: str):
        return ConversationPartData(
            conversation_id="conv_current",
            id="call_outbox",
            seq=1,
            tool_name="search_records",
            call_id="call_outbox",
            part_type="tool_request",
            status="completed",
        )

    async def _capture_cursor(_conversation_id: str):
        return object()

    monkeypatch.setattr(cached_result_module, "OUTBOX_READY_WAIT_SECONDS", 1.0)
    monkeypatch.setattr(cached_result_module, "capture_conversation_stream_wake_cursor", _capture_cursor)
    monkeypatch.setattr(
        "agentflow_core.first_party.builtins.cached_result.ConversationService.get_execution_response_by_call_id",
        _response,
    )
    monkeypatch.setattr(
        "agentflow_core.first_party.builtins.cached_result.ConversationService.get_execution_request_by_call_id",
        _completed_request,
    )

    result = await get_cached_result("call_outbox", runtime=_runtime())

    assert result == {"rows": [1]}
    assert lookups["count"] == 2


async def test_get_cached_result_waits_for_conversation_change_instead_of_polling(monkeypatch):
    lookups = {"count": 0}
    waits = {"count": 0}

    async def _response(_conversation_id: str, _call_id: str):
        lookups["count"] += 1
        if lookups["count"] < 3:
            return None
        return ConversationPartData(
            conversation_id="conv_current",
            id="call_outbox",
            seq=1,
            status="completed",
            tool_name="search_records",
            call_id="call_outbox",
            part_type="tool_response",
            output_data={"rows": [1]},
        )

    async def _completed_request(_conversation_id: str, _call_id: str):
        return ConversationPartData(
            conversation_id="conv_current",
            id="call_outbox",
            seq=1,
            tool_name="search_records",
            call_id="call_outbox",
            part_type="tool_request",
            status="completed",
        )

    async def _capture_cursor(_conversation_id: str):
        return object()

    async def _wait_for_change(_cursor, *, timeout_seconds: float):
        assert timeout_seconds > 0
        waits["count"] += 1
        return True

    monkeypatch.setattr(cached_result_module, "OUTBOX_READY_WAIT_SECONDS", 1.0)
    monkeypatch.setattr(cached_result_module, "capture_conversation_stream_wake_cursor", _capture_cursor)
    monkeypatch.setattr(cached_result_module, "wait_for_conversation_stream_change", _wait_for_change)
    monkeypatch.setattr(
        "agentflow_core.first_party.builtins.cached_result.ConversationService.get_execution_response_by_call_id",
        _response,
    )
    monkeypatch.setattr(
        "agentflow_core.first_party.builtins.cached_result.ConversationService.get_execution_request_by_call_id",
        _completed_request,
    )

    result = await get_cached_result("call_outbox", runtime=_runtime())

    assert result == {"rows": [1]}
    assert waits["count"] == 1
    assert lookups["count"] == 3


@pytest.mark.parametrize("notes", ["你好🙂" * 4_000, "x" * 600_000], ids=["request-fit", "history-and-request-fit"])
async def test_shortened_authored_summary_pages_its_own_saved_view(notes, monkeypatch):
    import json

    from agentflow_core.execution_contract import CACHED_TOOL_RESULT_KEY
    from agentflow_core.tool_results import result_bounding
    from agentflow_core.tool_results.response_content import format_tool_response_content
    from agentflow_core.tools.result_serialization import tool_result_to_json_string

    model = "openai/gpt-4o"
    monkeypatch.setattr(result_bounding, "get_model_context_window", lambda _model: 4_000)
    original = {"meetings": [{"notes": notes}]}
    summary = {"cache_id": "cr_0123456789ab", "summary": {"total": 1, "preview": original["meetings"]}}
    part = ConversationPartData(
        conversation_id="conv_current",
        id="call_meetings",
        seq=1,
        status="completed",
        part_type="tool_response",
        call_id="call_meetings",
        tool_name="meetings",
        output_data=original,
        extra_metadata={CACHED_TOOL_RESULT_KEY: summary},
    )

    async def response(_conversation_id, _call_id):
        return part

    monkeypatch.setattr(cached_result_module.ConversationService, "get_execution_response_by_call_id", response)
    live = tool_result_to_json_string(
        summary,
        tool_name="meetings",
        tool_call_id="call_meetings",
        retrieval_source="tool_response",
        retrieval_view="summary",
    )
    assert live == format_tool_response_content(part)
    [fitted] = result_bounding.fit_tool_messages_to_model(
        [
            {
                "role": "tool",
                "tool_call_id": "call_meetings",
                "name": "meetings",
                "content": live,
                CACHED_TOOL_RESULT_KEY: summary,
            }
        ],
        model=model,
    )
    hint = json.loads(fitted["content"])["retrieval"]
    assert hint["cache_id"] == "call_meetings" and hint["view"] == "summary"
    runtime = build_tool_runtime_context(
        call_id="call_hydrate",
        conversation_id="conv_current",
        result_model=model,
        result_budget_tokens=1_000,
    )
    recovered = []
    start = 0
    while start is not None:
        page = await get_cached_result(
            hint["cache_id"],
            view=hint["view"],
            path="summary.preview[0].notes",
            start_char=start,
            runtime=runtime,
        )
        assert page["view"] == "summary"
        recovered.append(page["text"])
        start = page["next_start_char"]
    assert "".join(recovered) == notes
    original_page = await get_cached_result("call_meetings", path="meetings[0].notes", runtime=runtime)
    assert original_page["text"] == notes[: len(original_page["text"])]
    assert part.output_data == original
