import json

import pytest

from agentflow_core.domain_errors import ToolResultContractError
from agentflow_core.exceptions import ErrorInfo
from agentflow_core.models.core_models import ToolResponse
from agentflow_core.tool_results import result_serialization
from agentflow_core.tool_results.result_bounding import STORED_RESULT_MAX_CHARS
from agentflow_core.tool_results.result_serialization import (
    completed_without_output_tool_result,
    validate_retrieval_source,
)
from agentflow_core.tools.result_serialization import tool_result_to_json_string


def test_validate_retrieval_source_rejects_unknown_source():
    assert validate_retrieval_source("tool_response") == "tool_response"
    assert validate_retrieval_source("sub_agent_response") == "sub_agent_response"
    with pytest.raises(ValueError, match="Unsupported retrieval source"):
        validate_retrieval_source("tool_request")


def test_tool_history_serialization_preserves_every_artifact_id():
    artifact_ids = [f"art_{index:03d}" for index in range(75)]

    decoded = json.loads(
        tool_result_to_json_string(
            {"artifact_ids": artifact_ids, "result": "x" * (STORED_RESULT_MAX_CHARS + 1)},
            tool_name="artifact_fixture",
        )
    )

    assert len(json.dumps(decoded, ensure_ascii=False)) <= STORED_RESULT_MAX_CHARS
    assert decoded["artifact_ids"] == artifact_ids
    assert "artifact_ids" not in decoded["preview"]


def test_tool_history_serialization_preserves_artifact_ids_beyond_the_preview_budget():
    artifact_ids = [f"art_{index:04d}_{'x' * 120}" for index in range(500)]

    decoded = json.loads(
        tool_result_to_json_string({"artifact_ids": artifact_ids, "result": "x" * (STORED_RESULT_MAX_CHARS + 1)})
    )

    assert len(json.dumps(decoded, ensure_ascii=False)) <= STORED_RESULT_MAX_CHARS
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

    def fail_bound_result(*_args, **_kwargs):
        raise RuntimeError(f"api_key={fake_api_key}")

    monkeypatch.setattr(result_serialization, "bound_result", fail_bound_result)

    decoded = json.loads(tool_result_to_json_string({"value": "x"}, tool_name="fallback_fixture"))

    assert fake_api_key not in decoded["error_message"]
    assert "[REDACTED]" in decoded["error_message"]


def test_tool_history_serialization_preserves_small_success_result():
    payload = {"answer": 42, "items": [{"id": "one"}]}

    assert json.loads(tool_result_to_json_string(payload, tool_name="small_fixture")) == payload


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


def test_completed_without_output_tool_result_handles_missing_tool_name():
    assert completed_without_output_tool_result(None) == {
        "status": "completed",
        "result": None,
        "note": "Tool completed without returning any output.",
    }


@pytest.mark.parametrize("size", [STORED_RESULT_MAX_CHARS - 10, STORED_RESULT_MAX_CHARS + 1])
def test_stored_history_ceiling_includes_preview_envelope_metadata(size):
    encoded = tool_result_to_json_string({"body": "x" * size}, tool_name="source", tool_call_id="call_full")
    assert len(encoded) <= STORED_RESULT_MAX_CHARS
    envelope = json.loads(encoded)
    assert envelope["retrieval"]["cache_id"] == "call_full"
    assert envelope["truncations"] == [
        {"path": "body", "kind": "text", "shown_chars": len(envelope["preview"]["body"]), "total_chars": size}
    ]


def test_tool_history_serialization_preserves_json_supported_native_list_values():
    from datetime import datetime, timezone
    from decimal import Decimal
    from uuid import UUID

    from pydantic import BaseModel

    class Record(BaseModel):
        id: UUID

    identifier = UUID("00000000-0000-0000-0000-000000000001")
    value = ["first", datetime(2026, 10, 25, tzinfo=timezone.utc), Decimal("1.25"), Record(id=identifier)]
    encoded = tool_result_to_json_string(value, tool_name="native_values")
    assert json.loads(encoded) == ["first", "2026-10-25 00:00:00+00:00", "1.25", {"id": str(identifier)}]


@pytest.mark.parametrize(
    "value",
    [
        [{"document": "complete"}],
        True,
        42,
        {"type": "other", "result": [{"document": "business payload"}]},
        {"type": "string", "result": "business payload"},
        {"type": "string", "result": {"document": "business payload"}},
    ],
)
def test_execution_storage_preserves_json_values_and_envelope_shaped_business_objects(value):
    from agentflow_core.stored_tool_results import (
        tool_result_from_storage,
        tool_result_storage_metadata,
        tool_result_to_storage,
    )

    stored = tool_result_to_storage(value)
    assert tool_result_from_storage(stored, metadata=tool_result_storage_metadata(value)) == value


def test_unmarked_other_object_keeps_its_historical_business_shape():
    from agentflow_core.stored_tool_results import tool_result_from_storage

    business_value = {"type": "other", "result": ["preserve", "this", "object"]}
    assert tool_result_from_storage(business_value) == business_value
