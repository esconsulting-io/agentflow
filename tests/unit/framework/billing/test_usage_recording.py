"""Characterization tests for usage-recording helpers."""

import pytest

from framework.billing import usage_recording
from framework.models.executable import ExecutionContext


async def test_pre_dispatch_admission_rejection_records_nothing():
    recorded = await usage_recording.record_llm_usage_event(
        tenant_id="tenant-a",
        context=None,
        model="openai/gpt-5.4-mini",
        input_tokens=0,
        output_tokens=0,
        cached_tokens=0,
        cache_write_tokens=0,
        success=False,
        error_type="BudgetLimitReached",
    )

    assert recorded is False


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, True),
        ({"success": True}, False),
        ({"error_type": "RateLimitError"}, False),
        ({"error_type": None}, False),
        ({"provider_dispatch_attempt": object()}, False),
        ({"billable": True}, False),
        ({"total_cost_usd": 0.01}, False),
        ({"token_counts": (0, 0, 0, 0, 1)}, False),
    ],
)
def test_pre_dispatch_admission_rejection_predicate(overrides, expected):
    values = {
        "success": False,
        "error_type": "BudgetEnforcementUnavailable",
        "provider_dispatch_attempt": None,
        "billable": False,
        "total_cost_usd": 0,
        "token_counts": (0, 0, 0, 0, 0),
    }
    values.update(overrides)

    assert usage_recording._is_pre_dispatch_admission_rejection(**values) is expected


def test_canonical_optional_model_name(monkeypatch):
    monkeypatch.setattr(
        usage_recording, "get_canonical_model_id", lambda name: "canonical" if name == "known" else None
    )

    assert usage_recording._canonical_optional_model_name(None) is None
    assert usage_recording._canonical_optional_model_name("") is None
    assert usage_recording._canonical_optional_model_name("known") == "canonical"
    assert usage_recording._canonical_optional_model_name("unknown") == "unknown"


def test_usage_event_metadata_rejects_non_dict():
    with pytest.raises(ValueError, match="must be a dict"):
        usage_recording._usage_event_metadata(metadata=[("a", 1)], context=None, success=True)  # type: ignore[arg-type]


def test_usage_event_metadata_copies_without_execution_context():
    metadata = {"a": 1}

    event_metadata = usage_recording._usage_event_metadata(metadata=metadata, context=object(), success=True)

    assert event_metadata == {"a": 1}
    assert event_metadata is not metadata


def test_usage_event_metadata_takes_history_rewrite_on_success():
    context = ExecutionContext(call_id="call-1")
    context.note_history_rewrite("compaction", 12)

    event_metadata = usage_recording._usage_event_metadata(metadata=None, context=context, success=True)

    assert event_metadata == {"history_rewrite": {"kind": "compaction", "removed_tokens": 12}}
    assert context.history_rewrite is None


def test_usage_event_metadata_leaves_history_rewrite_on_failure():
    context = ExecutionContext(call_id="call-1")
    context.note_history_rewrite("eviction", 5)

    event_metadata = usage_recording._usage_event_metadata(metadata={}, context=context, success=False)

    assert event_metadata == {"history_rewrite": {"kind": "eviction", "removed_tokens": 5}}
    assert context.history_rewrite is not None


def test_usage_event_metadata_without_rewrite_records_none():
    event_metadata = usage_recording._usage_event_metadata(
        metadata=None, context=ExecutionContext(call_id="call-1"), success=True
    )

    assert event_metadata == {"history_rewrite": {"kind": "none", "removed_tokens": 0}}
