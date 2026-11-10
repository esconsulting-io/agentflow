"""Unit tests for guardrail review projection on conversation history."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from framework.database.base import AGENT_TEXT_PART_TYPE, ConversationPartData, ConversationRunData
from framework.guardrails.constants import (
    ADHERENCE_GUARDRAIL_ID,
    GUARDRAIL_BLOCK_STATE,
    GUARDRAIL_CAUTION_STATE,
    PII_GUARDRAIL_ID,
)
from framework.guardrails.review import (
    build_guardrail_evaluation_record,
    guardrail_evaluation_review,
    guardrail_review_from_assistant_extra,
    guardrail_review_from_run_metadata,
    index_runs_by_message_id,
    is_reviewable_guardrail_evaluation,
)
from framework.services.timeline_service import TimelineBuilder

_NOW = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)


def test_is_reviewable_guardrail_evaluation_ignores_clear_allowed():
    evaluation = {"status": "allowed", "state": 0, "triggered_guardrail_ids": []}
    assert is_reviewable_guardrail_evaluation(evaluation) is False


def test_is_reviewable_guardrail_evaluation_detects_caution_and_block():
    assert is_reviewable_guardrail_evaluation({"status": "caution", "state": GUARDRAIL_CAUTION_STATE}) is True
    assert is_reviewable_guardrail_evaluation({"status": "blocked", "state": GUARDRAIL_BLOCK_STATE}) is True
    assert is_reviewable_guardrail_evaluation({"status": "failed_open", "error_type": "TimeoutError"}) is True
    assert is_reviewable_guardrail_evaluation({"status": "block_pending", "state": GUARDRAIL_BLOCK_STATE}) is True
    assert is_reviewable_guardrail_evaluation({"status": "block_applying", "state": GUARDRAIL_BLOCK_STATE}) is True


def test_failed_closed_response_run_surfaces_on_review_above_failed_open():
    failed_closed = build_guardrail_evaluation_record(
        status="failed_closed",
        stage="response",
        execution_mode="blocking",
        guardrail_ids=[PII_GUARDRAIL_ID],
        latency_ms=15000,
        verdict=None,
        attempt=1,
        error_type="TimeoutError",
        error_message="guardrail model timed out",
    )
    failed_open = build_guardrail_evaluation_record(
        status="failed_open",
        stage="prompt",
        execution_mode="background",
        guardrail_ids=[ADHERENCE_GUARDRAIL_ID],
        latency_ms=120000,
        verdict=None,
        error_type="TimeoutError",
    )
    metadata = {
        "guardrails": {
            "evaluations": {"response:blocking": failed_closed, "prompt:background": failed_open},
        }
    }

    review = guardrail_review_from_run_metadata(metadata)

    assert review is not None
    assert review["status"] == "failed_closed"
    assert review["stage"] == "response"
    assert review["error_type"] == "TimeoutError"
    assert review["guardrail_ids"] == sorted([PII_GUARDRAIL_ID, ADHERENCE_GUARDRAIL_ID])


def test_guardrail_review_from_run_metadata_projects_keyed_review_payload():
    evaluation = {
        "status": "blocked",
        "state": GUARDRAIL_BLOCK_STATE,
        "label": "PII detected",
        "evidence": "email address",
        "triggered_guardrail_ids": [PII_GUARDRAIL_ID],
        "guardrail_ids": [PII_GUARDRAIL_ID, ADHERENCE_GUARDRAIL_ID],
        "latency_ms": 42,
        "evaluated_at": "2026-07-01T12:00:00",
    }
    metadata = {"guardrails": {"evaluations": {"prompt:background": evaluation}}}
    review = guardrail_review_from_run_metadata(metadata)
    expected = guardrail_evaluation_review(evaluation)
    expected["guardrail_ids"] = sorted(evaluation["guardrail_ids"])
    assert review == expected


def test_guardrail_review_prefers_worst_keyed_outcome_over_late_clear_result():
    review = guardrail_review_from_run_metadata(
        {
            "guardrails": {
                "evaluations": {
                    "response:background": {
                        "status": "flagged",
                        "state": GUARDRAIL_BLOCK_STATE,
                        "triggered_guardrail_ids": [ADHERENCE_GUARDRAIL_ID],
                        "evaluated_at": "2026-07-01T12:00:00",
                    },
                    "prompt:background": {
                        "status": "allowed",
                        "state": 0,
                        "triggered_guardrail_ids": [],
                        "evaluated_at": "2026-07-01T12:00:01",
                    },
                }
            }
        }
    )

    assert review is not None
    assert review["status"] == "flagged"
    assert review["triggered_guardrail_ids"] == [ADHERENCE_GUARDRAIL_ID]


def test_guardrail_review_from_assistant_extra_projects_replacement_part():
    review = guardrail_review_from_assistant_extra(
        {
            "guardrail_block": True,
            "guardrail_label": "Policy violation",
            "guardrail_evidence": "unsafe request",
            "guardrail_triggered_ids": [PII_GUARDRAIL_ID],
        }
    )
    assert review is not None
    assert review["status"] == "blocked"
    assert review["state"] == GUARDRAIL_BLOCK_STATE
    assert review["label"] == "Policy violation"
    assert review["triggered_guardrail_ids"] == [PII_GUARDRAIL_ID]


def test_index_runs_by_message_id_keeps_newest_run_per_message():
    runs = [
        ConversationRunData(
            id="run_new",
            conversation_id="conv_1",
            message_id="msg_1",
            started_at=_NOW,
            updated_at=_NOW,
            metadata={"guardrails": {"evaluations": {"prompt:background": {"status": "blocked", "state": 1}}}},
        ),
        ConversationRunData(
            id="run_old",
            conversation_id="conv_1",
            message_id="msg_1",
            started_at=_NOW,
            updated_at=_NOW,
            metadata={"guardrails": {"evaluations": {"prompt:background": {"status": "allowed", "state": 0}}}},
        ),
    ]
    indexed = index_runs_by_message_id(runs)
    assert indexed["msg_1"].id == "run_new"


def _guardrail_timeline_messages(
    user_part: ConversationPartData, assistant_part: ConversationPartData, run: ConversationRunData
) -> tuple[dict[str, Any], dict[str, Any]]:
    messages = TimelineBuilder([user_part, assistant_part], metrics=[], runs=[run]).build()
    return (
        next(message for message in messages if message["role"] == "user"),
        next(message for message in messages if message["role"] == "assistant"),
    )


def test_timeline_builder_attaches_guardrail_review_to_user_and_assistant_messages():
    user_part = ConversationPartData(
        id="msg_user",
        conversation_id="conv_guard",
        part_type="user",
        content="share my SSN",
        seq=1,
        call_id="call_root",
        parent_call_id=None,
        root_call_id="call_root",
        status="completed",
        started_at=_NOW,
        completed_at=_NOW,
        extra_metadata={},
        display_metadata={},
    )
    assistant_part = ConversationPartData(
        id="msg_block",
        conversation_id="conv_guard",
        part_type=AGENT_TEXT_PART_TYPE,
        content="I cannot help with that.",
        seq=2,
        call_id="call_root",
        parent_call_id=None,
        root_call_id="call_root",
        status="completed",
        started_at=_NOW,
        completed_at=_NOW,
        extra_metadata={
            "guardrail_block": True,
            "guardrail_label": "PII detected",
            "guardrail_triggered_ids": [PII_GUARDRAIL_ID],
        },
        display_metadata={},
    )
    run = ConversationRunData(
        id="run_1",
        conversation_id="conv_guard",
        message_id="msg_user",
        root_call_id="call_root",
        started_at=_NOW,
        updated_at=_NOW,
        metadata={
            "guardrails": {
                "evaluations": {
                    "prompt:background": {
                        "status": "blocked",
                        "state": GUARDRAIL_BLOCK_STATE,
                        "label": "PII detected",
                        "triggered_guardrail_ids": [PII_GUARDRAIL_ID],
                        "guardrail_ids": [PII_GUARDRAIL_ID],
                        "latency_ms": 17,
                    }
                }
            }
        },
    )

    user_message, assistant_message = _guardrail_timeline_messages(user_part, assistant_part, run)

    assert user_message["metadata"]["guardrails"]["status"] == "blocked"
    assert user_message["metadata"]["guardrails"]["state"] == GUARDRAIL_BLOCK_STATE
    assert assistant_message["metadata"]["guardrails"]["status"] == "blocked"
    assert assistant_message["metadata"]["guardrails"]["source"] == "assistant_replacement"


def test_timeline_builder_surfaces_caution_on_user_message_without_assistant_block():
    user_part = ConversationPartData(
        id="msg_user",
        conversation_id="conv_caution",
        part_type="user",
        content="maybe risky wording",
        seq=1,
        call_id="call_root",
        parent_call_id=None,
        root_call_id="call_root",
        status="completed",
        started_at=_NOW,
        completed_at=_NOW,
        extra_metadata={},
        display_metadata={},
    )
    assistant_part = ConversationPartData(
        id="msg_asst",
        conversation_id="conv_caution",
        part_type=AGENT_TEXT_PART_TYPE,
        content="Here is a normal answer.",
        seq=2,
        call_id="call_root",
        parent_call_id=None,
        root_call_id="call_root",
        status="completed",
        started_at=_NOW,
        completed_at=_NOW,
        extra_metadata={},
        display_metadata={},
    )
    run = ConversationRunData(
        id="run_1",
        conversation_id="conv_caution",
        message_id="msg_user",
        root_call_id="call_root",
        started_at=_NOW,
        updated_at=_NOW,
        metadata={
            "guardrails": {
                "evaluations": {
                    "prompt:background": {
                        "status": "caution",
                        "state": GUARDRAIL_CAUTION_STATE,
                        "label": "borderline topic",
                        "triggered_guardrail_ids": [ADHERENCE_GUARDRAIL_ID],
                        "guardrail_ids": [ADHERENCE_GUARDRAIL_ID],
                        "latency_ms": 9,
                    }
                }
            }
        },
    )

    user_message, assistant_message = _guardrail_timeline_messages(user_part, assistant_part, run)

    assert user_message["metadata"]["guardrails"]["status"] == "caution"
    assert "guardrails" not in assistant_message["metadata"]
