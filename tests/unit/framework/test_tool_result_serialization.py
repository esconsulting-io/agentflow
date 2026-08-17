import json

import pytest

from framework.models.core_models import ErrorInfo, ToolResponse
from framework.tools import result_serialization
from framework.tools.result_serialization import (
    ToolResultContractError,
    completed_without_output_tool_result,
    tool_result_fits_history,
    tool_result_to_json_string,
    validate_retrieval_source,
)


def test_validate_retrieval_source_rejects_unknown_source():
    assert validate_retrieval_source("tool_response") == "tool_response"
    assert validate_retrieval_source("sub_agent_response") == "sub_agent_response"
    with pytest.raises(ValueError, match="Unsupported retrieval source"):
        validate_retrieval_source("tool_request")


def test_tool_history_serialization_preserves_every_artifact_id():
    artifact_ids = [f"art_{index:03d}" for index in range(75)]

    decoded = json.loads(
        tool_result_to_json_string(
            {"artifact_ids": artifact_ids, "result": "x" * 20_000},
            tool_name="artifact_fixture",
        )
    )

    assert decoded["artifact_ids"] == artifact_ids
    assert "artifact_ids" not in decoded["preview"]


def test_tool_history_serialization_preserves_artifact_ids_beyond_the_preview_budget():
    artifact_ids = [f"art_{index:04d}_{'x' * 120}" for index in range(500)]

    decoded = json.loads(tool_result_to_json_string({"artifact_ids": artifact_ids, "result": "done"}))

    assert decoded["artifact_ids"] == artifact_ids
    assert "artifact_ids" not in decoded["preview"]


@pytest.mark.parametrize("artifact_ids", ["art_one", ["not_an_artifact"], [1], None])
def test_tool_history_serialization_rejects_invalid_artifact_ids(artifact_ids):
    with pytest.raises(ToolResultContractError, match="artifact_ids must be a list"):
        tool_result_to_json_string(
            {"artifact_ids": artifact_ids, "result": "done"},
            tool_name="invalid_artifact_fixture",
        )


def test_tool_history_serialization_accepts_an_empty_artifact_id_list():
    assert json.loads(tool_result_to_json_string({"artifact_ids": []})) == {"artifact_ids": []}


def test_tool_history_serialization_truncates_oversized_success_result(monkeypatch):
    payload = {
        "records": [{"id": f"rec_{index}", "description": "x" * 80} for index in range(100)],
        "next_page": "cursor_2",
    }
    log_calls = []

    with monkeypatch.context() as budget_patch:
        budget_patch.setattr(result_serialization, "MAX_TOOL_HISTORY_RESULT_CHARS", 2000)
        budget_patch.setattr(result_serialization, "HISTORY_RESULT_BUDGET_CHARS", 1000)
        budget_patch.setattr(result_serialization, "HISTORY_RESULT_PREVIEW_CHARS", 300)
        budget_patch.setattr(
            result_serialization.logger,
            "info",
            lambda msg, **kwargs: log_calls.append((msg, kwargs)),
        )
        serialized = tool_result_to_json_string(
            payload,
            tool_name="oversized_fixture",
            tool_call_id="call_oversized_fixture",
            include_retrieval_hint=True,
            retrieval_source="tool_response",
        )

    decoded = json.loads(serialized)

    assert decoded["tool_result_type"] == "tool_result_truncated_preview"
    assert decoded["tool_result_schema_version"] == 1
    assert decoded["tool_result_truncated"] is True
    assert decoded["tool_name"] == "oversized_fixture"
    # get_cached_result's schema is extra="forbid" with a single cache_id
    # parameter, so the hint must name exactly the keys a model can replay.
    assert decoded["retrieval"] == {
        "tool": "get_cached_result",
        "source": "tool_response",
        "cache_id": "call_oversized_fixture",
    }
    assert decoded["preview"]["next_page"] == "cursor_2"
    assert decoded["preview"]["records"]["total_items"] == 100
    assert decoded["preview"]["records"]["omitted_items"] > 0
    assert len(serialized) < 2000
    assert log_calls == [
        (
            "Tool result for 'oversized_fixture' exceeded the LLM-history size limit; serialized a bounded preview",
            {
                "event": "tool_result.history_truncated",
                "data": {
                    "tool_name": "oversized_fixture",
                    "tool_call_id": "call_oversized_fixture",
                    "has_retrieval_hint": True,
                    "max_history_chars": 2000,
                    "budget_chars": 1000,
                    "preview_chars": 300,
                },
            },
        )
    ]


def test_tool_history_serialization_omits_retrieval_without_tool_call_id(monkeypatch):
    payload = {"records": [{"id": f"rec_{index}", "description": "x" * 80} for index in range(100)]}

    with monkeypatch.context() as budget_patch:
        budget_patch.setattr(result_serialization, "MAX_TOOL_HISTORY_RESULT_CHARS", 2000)
        budget_patch.setattr(result_serialization, "HISTORY_RESULT_BUDGET_CHARS", 1000)
        budget_patch.setattr(result_serialization, "HISTORY_RESULT_PREVIEW_CHARS", 300)
        decoded = json.loads(tool_result_to_json_string(payload, tool_name="oversized_fixture"))

    assert decoded["tool_result_truncated"] is True
    assert "retrieval" not in decoded


def test_tool_history_serialization_omits_retrieval_unless_enabled(monkeypatch):
    payload = {"records": [{"id": f"rec_{index}", "description": "x" * 80} for index in range(100)]}

    with monkeypatch.context() as budget_patch:
        budget_patch.setattr(result_serialization, "MAX_TOOL_HISTORY_RESULT_CHARS", 2000)
        budget_patch.setattr(result_serialization, "HISTORY_RESULT_BUDGET_CHARS", 1000)
        budget_patch.setattr(result_serialization, "HISTORY_RESULT_PREVIEW_CHARS", 300)
        decoded = json.loads(
            tool_result_to_json_string(
                payload,
                tool_name="oversized_fixture",
                tool_call_id="call_oversized_fixture",
            )
        )

    assert decoded["tool_result_truncated"] is True
    assert "retrieval" not in decoded


def test_tool_history_serialization_rejects_retrieval_source_without_hint_flag():
    with pytest.raises(ValueError, match="only pass retrieval_source when a retrieval hint should be emitted"):
        tool_result_to_json_string(
            {"records": [{"id": "one"}]},
            tool_name="oversized_fixture",
            tool_call_id="call_oversized_fixture",
            retrieval_source="tool_response",
        )


def test_tool_history_serialization_bounds_oversized_error_payload(monkeypatch):
    payload = {"error_message": "x" * 5_000, "error_type": "ToolError"}

    with monkeypatch.context() as budget_patch:
        budget_patch.setattr(result_serialization, "MAX_TOOL_HISTORY_RESULT_CHARS", 2000)
        budget_patch.setattr(result_serialization, "HISTORY_RESULT_BUDGET_CHARS", 1000)
        budget_patch.setattr(result_serialization, "HISTORY_RESULT_PREVIEW_CHARS", 300)
        decoded = json.loads(
            tool_result_to_json_string(
                payload,
                tool_name="oversized_error_fixture",
                tool_call_id="call_oversized_error_fixture",
                include_retrieval_hint=True,
                retrieval_source="tool_response",
                error_result=True,
            )
        )

    assert decoded["tool_result_type"] == "tool_result_truncated_preview"
    assert decoded["tool_result_schema_version"] == 1
    assert decoded["tool_result_truncated"] is True
    assert decoded["tool_name"] == "oversized_error_fixture"
    assert decoded["preview"]["error_type"] == "ToolError"
    assert len(decoded["preview"]["error_message"]) < 500
    assert decoded["retrieval"]["cache_id"] == "call_oversized_error_fixture"


def test_compact_error_serialization_redacts_secrets():
    fake_api_key = "sk-live-compact-error-secret-1234567890"  # pragma: allowlist secret

    decoded = json.loads(
        tool_result_to_json_string(
            {"error_message": f"request failed: api_key={fake_api_key}", "error_type": "ToolError"},
            tool_name="compact_error_fixture",
            error_result=True,
        )
    )

    assert fake_api_key not in decoded["error_message"]
    assert "[REDACTED]" in decoded["error_message"]


def test_serialization_failure_redacts_fallback_error(monkeypatch):
    fake_api_key = "sk-live-fallback-error-secret-1234567890"  # pragma: allowlist secret

    def fail_bound_payload(*_args, **_kwargs):
        raise RuntimeError(f"api_key={fake_api_key}")

    monkeypatch.setattr(result_serialization, "_bound_payload_for_history", fail_bound_payload)

    decoded = json.loads(tool_result_to_json_string({"value": "x"}, tool_name="fallback_fixture"))

    assert fake_api_key not in decoded["error_message"]
    assert "[REDACTED]" in decoded["error_message"]


def test_tool_history_serialization_counts_omitted_dict_keys(monkeypatch):
    payload = {f"scalar_{index}": index for index in range(150)}
    payload.update({f"container_{index}": [index] for index in range(10)})

    with monkeypatch.context() as budget_patch:
        budget_patch.setattr(result_serialization, "MAX_TOOL_HISTORY_RESULT_CHARS", 2000)
        budget_patch.setattr(result_serialization, "HISTORY_RESULT_BUDGET_CHARS", 20_000)
        budget_patch.setattr(result_serialization, "HISTORY_RESULT_PREVIEW_CHARS", 300)
        decoded = json.loads(tool_result_to_json_string(payload, tool_name="many_keys_fixture"))

    assert decoded["tool_result_truncated"] is True
    assert decoded["preview"]["__omitted_keys__"] == 80
    assert sum(1 for key in decoded["preview"] if key.startswith("scalar_")) == 80
    assert not any(key.startswith("container_") for key in decoded["preview"])


def test_tool_history_serialization_preserves_small_success_result():
    payload = {"answer": 42, "items": [{"id": "one"}]}

    assert json.loads(tool_result_to_json_string(payload, tool_name="small_fixture")) == payload


@pytest.mark.parametrize(
    "payload",
    [
        {"answer": 42, "items": [{"id": "one"}]},
        "short text",
        None,
    ],
)
def test_tool_result_fits_history_accepts_values_the_serializer_preserves(payload):
    assert tool_result_fits_history(payload) is True
    assert json.loads(tool_result_to_json_string(payload)) == payload


@pytest.mark.parametrize(
    ("payload", "limit_name", "limit_value"),
    [
        ({"text": "x" * 301}, "HISTORY_RESULT_PREVIEW_CHARS", 300),
        ({f"key_{index}": index for index in range(81)}, "MAX_HISTORY_CONTAINER_KEYS", 80),
        ({"items": list(range(51))}, "MAX_HISTORY_CONTAINER_ITEMS", 50),
        ({"one": {"two": {"three": {"four": {"five": {"six": {"seven": "too deep"}}}}}}}, None, None),
    ],
)
def test_tool_result_fits_history_rejects_every_serializer_truncation_dimension(
    monkeypatch,
    payload,
    limit_name,
    limit_value,
):
    if limit_name is not None:
        monkeypatch.setattr(result_serialization, limit_name, limit_value)

    assert tool_result_fits_history(payload) is False
    assert json.loads(tool_result_to_json_string(payload))["tool_result_truncated"] is True


@pytest.mark.parametrize(
    "payload",
    [
        {"data": [1], "error_message": "partial"},
        {
            "data": [1],
            "error_message": "2 of 10 fetches failed",
            "error_type": "PartialFetchWarning",
            "retryable": False,
        },
        {"error_message": "stored business value", "error_type": "BusinessField"},
    ],
)
def test_tool_history_serialization_preserves_error_message_success_payloads(payload):

    assert json.loads(tool_result_to_json_string(payload, tool_name="partial_fixture")) == payload


def test_tool_history_serialization_preserves_executor_diagnostic_error_payload():
    payload = {
        "error_message": "Tool result persistence failed.",
        "error_type": "ToolPersistenceError",
        "persistence_op": "ExecutionService.complete_execution_part",
        "original_error_type": "TimeoutError",
        "original_error_message": "database unavailable",
    }

    assert (
        json.loads(tool_result_to_json_string(payload, tool_name="persistence_fixture", error_result=True)) == payload
    )


def test_tool_history_serialization_compacts_explicit_framework_error_payload():
    payload = {
        "error_message": "boom",
        "error_type": "ToolError",
        "retryable": False,
    }

    assert json.loads(tool_result_to_json_string(payload, tool_name="error_fixture", error_result=True)) == payload


def test_error_serialization_redacts_secrets_in_error_messages():
    fake_api_key = "sk-live-super-secret-value-1234567890"  # pragma: allowlist secret
    fake_github_token = "ghp_abcdefghijklmnopqrstuvwxyz123456"  # pragma: allowlist secret

    exception_payload = json.loads(
        tool_result_to_json_string(
            RuntimeError(f"request failed: api_key={fake_api_key}"),
            tool_name="crm_lookup",
        )
    )
    assert fake_api_key not in exception_payload["error_message"]
    assert "[REDACTED]" in exception_payload["error_message"]

    response_payload = json.loads(
        tool_result_to_json_string(
            ToolResponse(
                name="crm_lookup",
                call_id="call_redact_1",
                result=None,
                error=ErrorInfo(
                    error_message=f"upstream rejected token={fake_github_token}",
                    error_type="ToolError",
                ),
            ),
            tool_name="crm_lookup",
        )
    )
    assert fake_github_token not in response_payload["error_message"]
    assert "[REDACTED]" in response_payload["error_message"]


def test_tool_response_error_serialization_preserves_retryable_hint():
    response = ToolResponse(
        name="calculator",
        call_id="tool_call_1",
        error=ErrorInfo(
            error_message="Approval request timed out for tool 'calculator'",
            error_type="APPROVAL_TIMEOUT",
            retryable=False,
        ),
    )

    decoded = json.loads(tool_result_to_json_string(response, tool_name="calculator", error_result=True))

    assert decoded == {
        "error_message": "Approval request timed out for tool 'calculator'",
        "error_type": "APPROVAL_TIMEOUT",
        "retryable": False,
    }


def test_tool_history_serialization_preserves_unicode_without_escape_bloat(monkeypatch):
    message = "会议👍"
    payload = {"message": message}

    with monkeypatch.context() as budget_patch:
        budget_patch.setattr(result_serialization, "HISTORY_RESULT_BUDGET_CHARS", len("message") + 8 + len(message))
        budget_patch.setattr(result_serialization, "HISTORY_RESULT_PREVIEW_CHARS", 32)
        serialized = tool_result_to_json_string(payload, tool_name="unicode_fixture")

    assert "\\u" not in serialized
    assert message in serialized
    assert json.loads(serialized) == payload


def test_completed_without_output_tool_result_handles_missing_tool_name():
    assert completed_without_output_tool_result(None) == {
        "status": "completed",
        "result": None,
        "note": "Tool completed without returning any output.",
    }
