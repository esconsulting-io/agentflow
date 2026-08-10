import pytest

from framework.database.base import (
    is_trace_phase_request_part_type,
    is_trace_phase_response_part_type,
)
from framework.services.execution_contract import (
    TERMINAL_OUTCOME_BLOCKED,
    TERMINAL_OUTCOME_EXECUTION_TIMEOUT,
    TERMINAL_OUTCOME_QUESTION_TIMEOUT,
    TERMINAL_OUTCOME_USER_STOPPED,
    build_execution_response_part_id,
    execution_kind_for_part_type,
    is_execution_request_part_type,
    is_execution_response_part_type,
    is_pending_status,
    is_terminal_status,
    request_part_type_for_kind,
    response_part_type_for_kind,
    terminal_outcome_from_metadata,
    validate_execution_status,
    validate_request_response_pair,
    validate_terminal_outcome_status,
)

pytestmark = pytest.mark.unit


def test_build_execution_response_part_id_appends_stable_suffix():
    assert build_execution_response_part_id("tool_call_1") == "tool_call_1__response"


def test_build_execution_response_part_id_preserves_uuid_shape():
    # Real call_ids are UUIDs with prefixes; must pass through unchanged.
    raw = "tool_7d2f3a4b5c6d7e8f9a0b1c2d"
    assert build_execution_response_part_id(raw) == f"{raw}__response"


def test_build_execution_response_part_id_rejects_empty_call_id():
    with pytest.raises(ValueError, match="call_id is required"):
        build_execution_response_part_id("")


@pytest.mark.parametrize(
    ("kind", "request_part_type", "response_part_type"),
    [
        ("tool", "tool_request", "tool_response"),
        ("sub_agent", "sub_agent_request", "sub_agent_response"),
    ],
)
def test_execution_kind_part_type_mappings(kind, request_part_type, response_part_type):
    assert request_part_type_for_kind(kind) == request_part_type
    assert response_part_type_for_kind(kind) == response_part_type
    assert execution_kind_for_part_type(request_part_type) == kind
    assert execution_kind_for_part_type(response_part_type) == kind
    validate_request_response_pair(request_part_type, response_part_type)


def test_trace_phase_part_types_are_not_generic_execution_parts():
    assert is_trace_phase_request_part_type("phase_request")
    assert is_trace_phase_response_part_type("phase_response")
    assert not is_execution_request_part_type("phase_request")
    assert not is_execution_response_part_type("phase_response")


def test_validate_request_response_pair_rejects_crossed_kind():
    with pytest.raises(ValueError, match="does not match"):
        validate_request_response_pair("tool_request", "sub_agent_response")


@pytest.mark.parametrize("status", ["queued", "running"])
def test_pending_statuses(status):
    assert is_pending_status(status)
    assert not is_terminal_status(status)
    assert validate_execution_status(status) == status


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
def test_terminal_statuses(status):
    assert is_terminal_status(status)
    assert not is_pending_status(status)
    assert validate_execution_status(status) == status


def test_validate_execution_status_rejects_processing_for_conversation_parts():
    with pytest.raises(ValueError, match="Unsupported execution status"):
        validate_execution_status("processing")


@pytest.mark.parametrize(
    ("outcome", "status"),
    [
        (TERMINAL_OUTCOME_QUESTION_TIMEOUT, "completed"),
        (TERMINAL_OUTCOME_USER_STOPPED, "cancelled"),
        (TERMINAL_OUTCOME_BLOCKED, "cancelled"),
        (TERMINAL_OUTCOME_EXECUTION_TIMEOUT, "failed"),
    ],
)
def test_validate_terminal_outcome_status_accepts_expected_pairs(outcome, status):
    assert validate_terminal_outcome_status(outcome, status) == status


@pytest.mark.parametrize(
    ("outcome", "status"),
    [
        (TERMINAL_OUTCOME_USER_STOPPED, "completed"),
        (TERMINAL_OUTCOME_EXECUTION_TIMEOUT, "running"),
    ],
)
def test_validate_terminal_outcome_status_rejects_mismatched_pairs(outcome, status):
    with pytest.raises(ValueError, match="does not match terminal_outcome"):
        validate_terminal_outcome_status(outcome, status)


def test_validate_terminal_outcome_status_rejects_empty_status():
    with pytest.raises(ValueError, match="Unsupported execution status"):
        validate_terminal_outcome_status(TERMINAL_OUTCOME_USER_STOPPED, "")


@pytest.mark.parametrize("metadata", [None, {}, {"terminal_outcome": None}, {"execution_status": "failed"}])
def test_terminal_outcome_from_metadata_returns_none_pair_without_outcome(metadata):
    assert terminal_outcome_from_metadata(metadata) == (None, None)


def test_terminal_outcome_from_metadata_derives_status_when_absent():
    assert terminal_outcome_from_metadata({"terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED}) == (
        TERMINAL_OUTCOME_USER_STOPPED,
        "cancelled",
    )


def test_terminal_outcome_from_metadata_accepts_matching_explicit_status():
    metadata = {"terminal_outcome": TERMINAL_OUTCOME_EXECUTION_TIMEOUT, "execution_status": "failed"}
    assert terminal_outcome_from_metadata(metadata) == (TERMINAL_OUTCOME_EXECUTION_TIMEOUT, "failed")


def test_terminal_outcome_from_metadata_rejects_mismatched_status():
    with pytest.raises(ValueError, match="does not match terminal_outcome"):
        terminal_outcome_from_metadata(
            {"terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED, "execution_status": "running"}
        )


@pytest.mark.parametrize(
    "metadata",
    [
        {"terminal_outcome": "not_a_real_outcome"},
        {"terminal_outcome": 7},
        {"terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED, "execution_status": 3},
    ],
)
def test_terminal_outcome_from_metadata_rejects_malformed_values(metadata):
    with pytest.raises(ValueError):
        terminal_outcome_from_metadata(metadata)
