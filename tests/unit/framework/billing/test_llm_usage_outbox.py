from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
import json
from typing import Any
import uuid

import pytest

from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
from framework.services import outbox_handlers, outbox_service

pytestmark = pytest.mark.unit


def _payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "usage_event_key": "usage_evt_01",
        "created_at": "2026-08-15T12:34:56+00:00",
        "tenant_name": "tenant-a",
        "user_id": "afp:v1:ada",
        "principal_type": "human",
        "agent_id": "agent_01",
        "agent_name": "MainAgent",
        "conversation_id": "conv_01",
        "call_id": "call_01",
        "provider": "openai",
        "model_name": "openai/gpt-5.4",
        "input_tokens": 101,
        "output_tokens": 23,
        "cached_tokens": 17,
        "cache_write_tokens": 5,
        "reasoning_tokens": 11,
        "input_cost_usd": 0.001,
        "output_cost_usd": 0.002,
        "cached_cost_usd": 0.0001,
        "cache_write_cost_usd": 0.0002,
        "total_cost_usd": 0.0033,
        "pricing_version": "catalog-2026-08-15",
        "pricing_basis": {"service_tier": "batch", "rate_tier": "standard"},
        "duration_ms": 987,
        "success": True,
        "error_type": None,
        "metadata": {"operation": "provider_batch", "item_count": 4},
    }
    payload.update(overrides)
    return payload


def test_exact_payload_snapshot_and_round_trip() -> None:
    payload = _payload()

    usage_event = LlmUsageOutboxPayload.decode(payload)

    assert usage_event.to_payload() == payload
    assert LlmUsageOutboxPayload.decode(usage_event.to_payload()) == usage_event
    with pytest.raises(FrozenInstanceError):
        usage_event.total_cost_usd = 1.0  # type: ignore[misc]


@pytest.mark.parametrize(
    "field_name",
    [
        "input_cost_usd",
        "output_cost_usd",
        "cached_cost_usd",
        "cache_write_cost_usd",
        "total_cost_usd",
    ],
)
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_every_cost_rejects_non_finite_values(field_name: str, value: float) -> None:
    with pytest.raises(ValueError, match=field_name):
        LlmUsageOutboxPayload.decode(_payload(**{field_name: value}))


@pytest.mark.parametrize(
    "field_name",
    [
        "input_tokens",
        "output_tokens",
        "cached_tokens",
        "cache_write_tokens",
        "reasoning_tokens",
        "input_cost_usd",
        "output_cost_usd",
        "cached_cost_usd",
        "cache_write_cost_usd",
        "total_cost_usd",
        "duration_ms",
    ],
)
def test_every_numeric_field_rejects_bool_as_int(field_name: str) -> None:
    with pytest.raises(ValueError, match=field_name):
        LlmUsageOutboxPayload.decode(_payload(**{field_name: True}))


@pytest.mark.parametrize(
    "field_name",
    ["usage_event_key", "tenant_name", "provider", "model_name", "pricing_version"],
)
@pytest.mark.parametrize("value", ["", "   ", " padded", "padded "])
def test_required_strings_reject_blank_and_padding(field_name: str, value: str) -> None:
    with pytest.raises(ValueError, match=field_name):
        LlmUsageOutboxPayload.decode(_payload(**{field_name: value}))


def test_created_at_requires_timezone_and_projects_aware_utc() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        LlmUsageOutboxPayload.decode(_payload(created_at="2026-08-15T12:34:56"))

    usage_event = LlmUsageOutboxPayload.decode(_payload(created_at="2026-08-15T08:34:56-04:00"))

    expected = datetime(2026, 8, 15, 12, 34, 56, tzinfo=timezone.utc)
    assert usage_event.created_at == expected
    assert usage_event.indexed_column_projection()["usage_created_at"] == expected
    assert usage_event.sql_bind_projection()["created_at"] == expected


@pytest.mark.parametrize("principal_type", ["human", "service", "system"])
def test_principal_enum_accepts_only_accounting_principals(principal_type: str) -> None:
    assert LlmUsageOutboxPayload.decode(_payload(principal_type=principal_type)).principal_type == principal_type


@pytest.mark.parametrize("principal_type", [None, "user", "machine", "SYSTEM", 1, ["human"]])
def test_principal_enum_rejects_other_values(principal_type: object) -> None:
    with pytest.raises(ValueError, match="principal_type"):
        LlmUsageOutboxPayload.decode(_payload(principal_type=principal_type))


def test_legacy_queued_payload_defaults_are_explicit_and_stable() -> None:
    legacy_payload = _payload()
    for field_name in (
        "principal_type",
        "input_tokens",
        "output_tokens",
        "cached_tokens",
        "cache_write_tokens",
        "reasoning_tokens",
        "input_cost_usd",
        "output_cost_usd",
        "cached_cost_usd",
        "cache_write_cost_usd",
        "total_cost_usd",
        "pricing_basis",
        "metadata",
    ):
        legacy_payload.pop(field_name)

    omitted = LlmUsageOutboxPayload.decode(legacy_payload)
    explicit_none = LlmUsageOutboxPayload.decode(
        {
            **legacy_payload,
            "input_tokens": None,
            "output_tokens": None,
            "cached_tokens": None,
            "cache_write_tokens": None,
            "reasoning_tokens": None,
            "input_cost_usd": None,
            "output_cost_usd": None,
            "cached_cost_usd": None,
            "cache_write_cost_usd": None,
            "total_cost_usd": None,
            "pricing_basis": None,
            "metadata": None,
        }
    )

    assert omitted.principal_type == "system"
    assert omitted.to_payload() == explicit_none.to_payload()
    assert omitted.to_payload()["metadata"] == {}
    assert omitted.to_payload()["pricing_basis"] == {}
    assert omitted.total_cost_usd == 0.0


def test_created_at_none_and_omitted_keep_handler_default_but_cannot_be_indexed() -> None:
    omitted_payload = _payload()
    omitted_payload.pop("created_at")

    omitted = LlmUsageOutboxPayload.decode(omitted_payload)
    explicit_none = LlmUsageOutboxPayload.decode(_payload(created_at=None))

    assert omitted.created_at is None
    assert explicit_none.created_at is None
    assert "created_at" not in omitted.sql_bind_projection()
    with pytest.raises(ValueError, match="required for outbox indexing"):
        omitted.indexed_column_projection()


def test_unknown_durable_keys_are_rejected() -> None:
    with pytest.raises(ValueError, match="unknown fields"):
        LlmUsageOutboxPayload.decode({**_payload(), "normalized_cost": 0.0033})


def test_budget_attribution_round_trips_and_projects_typed_recovery_columns() -> None:
    operation_id = "00000000-0000-0000-0000-000000000042"
    payload = _payload(
        budget_provider="xplor",
        budget_subject_type="hq_pool",
        budget_subject_id="hq-1",
        budget_subject_key="a" * 64,
        attribution_provider="xplor",
        attribution_subject_type="account",
        attribution_subject_id="account-2",
        attribution_subject_key="b" * 64,
        budget_period_start="2026-08-01",
        budget_policy_id="xplor-independent-account",
        budget_policy_version=3,
        budget_policy_digest="c" * 64,
        budget_operation_id=operation_id,
        budget_reporting_lineage=[{"subjectType": "hq", "subjectId": "hq-1"}],
        budget_context_snapshot={"provider": "xplor"},
        requested_model_name="chat-latest",
        resolved_model_name="bedrock/claude",
        served_model_name="bedrock/claude",
        operation_name="chat_completion",
        service_tier="priority",
    )

    usage_event = LlmUsageOutboxPayload.decode(payload)

    assert usage_event.to_payload() == payload
    assert usage_event.indexed_column_projection()["usage_budget_operation_id"] == uuid.UUID(operation_id)
    assert usage_event.indexed_column_projection()["usage_budget_event_key"] == payload["usage_event_key"]
    assert usage_event.sql_bind_projection()["budget_operation_id"] == uuid.UUID(operation_id)


class _ScalarResult:
    def __init__(self, value: str) -> None:
        self.value = value

    def scalar_one(self) -> str:
        return self.value

    def scalar_one_or_none(self) -> str:
        return self.value


class _CapturingSession:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def execute(self, statement: object, params: dict[str, Any]) -> _ScalarResult:
        self.calls.append((str(statement), params))
        return _ScalarResult("00000000-0000-0000-0000-000000000001")


@pytest.mark.asyncio
async def test_enqueue_index_and_handler_use_identical_codec_projections() -> None:
    payload = _payload()
    usage_event = LlmUsageOutboxPayload.decode(payload)
    enqueue_session = _CapturingSession()
    handler_session = _CapturingSession()

    await outbox_service.enqueue_outbox_in_session(
        enqueue_session,
        outbox_handlers.HANDLER_RECORD_LLM_USAGE,
        payload,
    )
    await outbox_handlers._record_llm_usage(payload, session=handler_session)

    enqueue_params = enqueue_session.calls[0][1]
    persisted_payload = json.loads(enqueue_params["payload"])
    for key, value in usage_event.indexed_column_projection().items():
        assert enqueue_params[key] == value
    assert persisted_payload == usage_event.to_payload()
    assert handler_session.calls[0][1] == usage_event.sql_bind_projection()


def test_projection_returns_defensive_json_objects() -> None:
    usage_event = LlmUsageOutboxPayload.decode(_payload())
    payload = usage_event.to_payload()
    payload["metadata"]["operation"] = "mutated"
    payload["pricing_basis"]["service_tier"] = "priority"

    assert usage_event.metadata["operation"] == "provider_batch"
    assert usage_event.pricing_basis["service_tier"] == "batch"


def test_timestamp_normalization_retains_the_exact_instant() -> None:
    offset = timezone(timedelta(hours=5, minutes=30))
    source = datetime(2026, 8, 15, 18, 4, 56, tzinfo=offset)

    usage_event = LlmUsageOutboxPayload.decode(_payload(created_at=source.isoformat()))

    assert usage_event.created_at == datetime(2026, 8, 15, 12, 34, 56, tzinfo=timezone.utc)
