"""Root-scope tool-result reconstruction parity with the sub-agent scope.

A persisted tool_response whose ``output_data`` is a valid-but-falsy value
(``{}``, ``[]``, ``0``, ``False``, ``""``) must serialize to that value on the
root rebuild path (``_HistoryRebuilder._build_tool_result``) exactly as it does
on the sub-agent path (``format_tool_response_content``). Gating on truthiness
instead of ``is not None`` made the same persisted row reconstruct differently
by scope and substituted the literal ``"No output"`` placeholder for a real
empty result, so the model saw a different conversation depending on which
agent replayed it.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agentflow_core.conversations.history_rebuilder import _INTERRUPTED_TOOL_PLACEHOLDER, _HistoryRebuilder
from agentflow_core.tool_results.response_content import format_tool_response_content


def _tool_request_part(call_id: str = "call_1", *, status: str = "completed") -> SimpleNamespace:
    return SimpleNamespace(
        id="req_1",
        part_id="req_1",
        part_type="tool_request",
        call_id=call_id,
        tool_name="list_records",
        input_data={"q": "x"},
        output_data=None,
        error_info=None,
        extra_metadata=None,
        status=status,
        seq=1,
        parent_call_id=None,
    )


def _tool_response_part(call_id: str = "call_1", *, output_data, status: str = "completed") -> SimpleNamespace:
    return SimpleNamespace(
        id="resp_1",
        part_id="resp_1",
        part_type="tool_response",
        call_id=call_id,
        tool_name="list_records",
        input_data=None,
        output_data=output_data,
        error_info=None,
        extra_metadata=None,
        status=status,
        seq=2,
        parent_call_id=None,
    )


def _rebuilder(parts) -> _HistoryRebuilder:
    rb = _HistoryRebuilder(conversation_id="conv", parent_call_id=None, all_parts=parts)
    # _build_tool_result resolves the response row through the call_id index,
    # which the build pipeline populates after scoping.
    rb._index_request_response_pairs()
    return rb


def _build_root_result(output_data) -> str:
    """Reconstruct the root-scope tool message content for a completed tool
    whose response row carries ``output_data``."""
    req = _tool_request_part()
    resp = _tool_response_part(output_data=output_data)
    return _rebuilder([req, resp])._build_tool_result(req)


def _completed_without_output_marker() -> dict:
    return {
        "status": "completed",
        "result": None,
        "note": "Tool 'list_records' completed without returning any output.",
    }


@pytest.mark.parametrize("falsy", [{}, [], 0, False, ""])
def test_root_falsy_output_serializes_value_not_placeholder(falsy):
    root_content = _build_root_result(falsy)
    # The value round-trips as JSON rather than being clobbered to "No output".
    assert root_content != "No output"
    assert root_content != _INTERRUPTED_TOOL_PLACEHOLDER
    # The serialized payload preserves the falsy result body verbatim.
    assert json.loads(root_content) == falsy


@pytest.mark.parametrize("falsy", [{}, [], 0, False, ""])
def test_root_matches_sub_agent_scope_for_falsy_output(falsy):
    root_content = _build_root_result(falsy)
    sub_content = format_tool_response_content(_tool_response_part(output_data=falsy))
    assert root_content == sub_content


def test_completed_none_output_uses_completed_without_output_marker_across_scopes():
    root_content = _build_root_result(None)
    sub_content = format_tool_response_content(_tool_response_part(output_data=None))
    root_marker_content = _build_root_result(_completed_without_output_marker())
    sub_marker_content = format_tool_response_content(
        _tool_response_part(output_data=_completed_without_output_marker())
    )

    expected = _completed_without_output_marker()
    assert root_content == sub_content == root_marker_content == sub_marker_content
    assert json.loads(root_content) == expected


def test_rebuild_preserves_completed_error_message_payload_across_scopes():
    output_data = {"error_message": "stored business value", "error_type": "BusinessField"}

    root_content = _build_root_result(output_data)
    sub_content = format_tool_response_content(_tool_response_part(output_data=output_data))

    assert root_content == sub_content
    assert json.loads(root_content) == output_data


def test_rebuild_preserves_failed_diagnostic_error_payload_across_scopes():
    output_data = {
        "error_message": "Tool result persistence failed.",
        "error_type": "ToolPersistenceError",
        "persistence_op": "ExecutionService.complete_execution_part",
        "original_error_type": "TimeoutError",
        "original_error_message": "database unavailable",
    }
    req = _tool_request_part(status="failed")
    resp = _tool_response_part(output_data=output_data, status="failed")

    root_content = _rebuilder([req, resp])._build_tool_result(req)
    sub_content = format_tool_response_content(resp)

    assert root_content == sub_content
    assert json.loads(root_content) == output_data


def test_root_completed_no_response_row_uses_completed_without_output_marker():
    req = _tool_request_part(status="completed")
    rb = _rebuilder([req])
    assert json.loads(rb._build_tool_result(req)) == _completed_without_output_marker()


def test_root_no_response_row_without_terminal_status_is_interrupted():
    req = _tool_request_part(status="failed_partial")
    rb = _rebuilder([req])
    assert rb._build_tool_result(req) == _INTERRUPTED_TOOL_PLACEHOLDER


def test_root_non_blocking_reads_status_from_source():
    # A still-running tool with no response row reports the non-blocking shape,
    # reading status uniformly from ``source`` (here the request row itself).
    req = _tool_request_part(status="running")
    rb = _rebuilder([req])
    payload = json.loads(rb._build_tool_result(req))
    assert payload["status"] == "running"
    assert payload["mode"] == "non_blocking"
