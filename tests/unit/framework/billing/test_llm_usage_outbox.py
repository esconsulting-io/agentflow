"""Usage-envelope validation, exact charges, and durable projections.

Shared-validator matrices cover every field and every invalid-value category,
without repeating each category for every field.
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from typing import Any
from unittest.mock import AsyncMock
import uuid

import pytest

from framework.billing.attempt_price_snapshot import AttemptPriceRate, AttemptPriceSnapshot
from framework.billing.execution_charges import (
    BillableLineItem,
    ExecutionCharge,
    as_estimated_ceiling,
    request_ceiling_charge,
)
from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
from framework.billing.llm_usage_writer import LlmUsageEventConflict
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
        "accounting_contract_version": 0,
    }
    payload.update(overrides)
    return payload


def _charge_fields(**overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "billable_line_items": [
            {
                "meter": "input_tokens",
                "quantity": "100",
                "unit": "token",
                "unit_size": "1000000",
                "unit_price": "10",
                "amount": "0.001",
                "rate_entry_id": "rate-input",
                "dimensions": {"service_tier": "standard"},
            },
            {
                "meter": "output_tokens",
                "quantity": "20",
                "unit": "token",
                "unit_size": "1000000",
                "unit_price": "100",
                "amount": "0.002",
                "rate_entry_id": "rate-output",
                "dimensions": {"service_tier": "standard"},
            },
        ],
        "charge_source": "rate_card",
        "charge_currency": "USD",
        "charge_source_reference": "rate-card-v7",
        "charge_digest": "7e03379d515ebbfdb20ff3a631e6b19fc9597601cb843b0bed1d01aaed084648",
        "installation_id": "installation-primary",
        "billing_scope_id": "billing-openai-platform",
        "credential_version_id": "credential-v3",
        "rate_card_id": "rate-card-v7",
        "accounting_contract_version": 1,
    }
    fields.update(overrides)
    return fields


def test_exact_payload_snapshot_and_round_trip() -> None:
    payload = _payload()

    usage_event = LlmUsageOutboxPayload.decode(payload)

    expected_payload = dict(payload)
    for field_name in (
        "input_cost_usd",
        "output_cost_usd",
        "cached_cost_usd",
        "cache_write_cost_usd",
        "total_cost_usd",
    ):
        expected_payload[field_name] = str(Decimal(str(payload[field_name])))
    expected_payload["usage_event_digest"] = usage_event.usage_event_digest
    assert usage_event.to_payload() == expected_payload
    assert LlmUsageOutboxPayload.decode(usage_event.to_payload()) == usage_event
    with pytest.raises(FrozenInstanceError):
        usage_event.total_cost_usd = 1.0  # type: ignore[misc]


def test_exact_execution_charge_round_trips_and_projects_generic_line_items() -> None:
    usage_event = LlmUsageOutboxPayload.decode(
        _payload(
            input_cost_usd="0.001",
            output_cost_usd="0.002",
            cached_cost_usd="0",
            cache_write_cost_usd="0",
            total_cost_usd="0.003",
            **_charge_fields(),
        )
    )

    durable = usage_event.to_payload()
    assert durable["billable_line_items"] == _charge_fields()["billable_line_items"]
    assert durable["charge_digest"] == usage_event.execution_charge.digest
    assert LlmUsageOutboxPayload.decode(durable) == usage_event
    assert json.loads(usage_event.sql_bind_projection()["billable_line_items"]) == durable["billable_line_items"]
    assert usage_event.sql_bind_projection()["billing_scope_id"] == "billing-openai-platform"


def test_usage_event_digest_covers_immutable_event_facts_and_rejects_tampering() -> None:
    usage_event = LlmUsageOutboxPayload.decode(_payload())
    durable = usage_event.to_payload()

    assert len(usage_event.usage_event_digest) == 64
    assert usage_event.sql_bind_projection()["usage_event_digest"] == usage_event.usage_event_digest
    with pytest.raises(ValueError, match="usage_event_digest"):
        LlmUsageOutboxPayload.decode({**durable, "model_name": "openai/different-model"})


@pytest.mark.parametrize("field_name", ["quantity", "unit_size", "unit_price", "amount"])
def test_execution_charge_rejects_float_meter_values(field_name: str) -> None:
    line_items = _charge_fields()["billable_line_items"]
    line_items[0][field_name] = 1.0

    with pytest.raises(ValueError, match=field_name):
        LlmUsageOutboxPayload.decode(_payload(total_cost_usd="0.003", **_charge_fields(billable_line_items=line_items)))


def test_execution_charge_rejects_digest_or_total_that_does_not_match_lines() -> None:
    with pytest.raises(ValueError, match="charge_digest"):
        LlmUsageOutboxPayload.decode(_payload(total_cost_usd="0.003", **_charge_fields(charge_digest="0" * 64)))

    with pytest.raises(ValueError, match="total"):
        LlmUsageOutboxPayload.decode(_payload(total_cost_usd="0.004", **_charge_fields()))


def test_execution_charge_rejects_partial_envelope() -> None:
    with pytest.raises(ValueError, match="complete execution charge"):
        LlmUsageOutboxPayload.decode(_payload(charge_source="rate_card"))


@pytest.mark.parametrize(
    "field_name",
    ["billing_scope_id", "credential_version_id"],
)
def test_execution_charge_requires_complete_billing_identity(field_name: str) -> None:
    charge_fields = _charge_fields()
    charge_fields.pop(field_name)

    with pytest.raises(ValueError, match=field_name):
        LlmUsageOutboxPayload.decode(_payload(total_cost_usd="0.003", **charge_fields))


def test_legacy_contract_accepts_null_envelope_but_rejects_charge_identity() -> None:
    assert LlmUsageOutboxPayload.decode(_payload()).execution_charge is None

    with pytest.raises(ValueError, match="without an execution charge"):
        LlmUsageOutboxPayload.decode(_payload(installation_id="installation-primary"))


def test_versionless_success_decodes_as_legacy_during_expand_rollout() -> None:
    payload = _payload()
    payload.pop("accounting_contract_version")

    usage_event = LlmUsageOutboxPayload.decode(payload)

    assert usage_event.accounting_contract_version == 0
    assert usage_event.execution_charge is None


def test_current_failed_payload_is_versioned_without_inventing_a_charge() -> None:
    usage_event = LlmUsageOutboxPayload.decode(
        _payload(
            accounting_contract_version=1,
            success=False,
            error_type="ProviderError",
            input_cost_usd="0",
            output_cost_usd="0",
            cached_cost_usd="0",
            cache_write_cost_usd="0",
            total_cost_usd="0",
        )
    )

    assert usage_event.accounting_contract_version == 1
    assert usage_event.execution_charge is None
    assert usage_event.to_payload()["accounting_contract_version"] == 1
    assert usage_event.sql_bind_projection()["accounting_contract_version"] == 1


def test_current_failed_payload_cannot_record_spend_without_exact_charge_evidence() -> None:
    with pytest.raises(ValueError, match="cannot record spend without an execution charge"):
        LlmUsageOutboxPayload.decode(
            _payload(
                accounting_contract_version=1,
                success=False,
                error_type="ProviderError",
                input_cost_usd="0.001",
                output_cost_usd="0",
                cached_cost_usd="0",
                cache_write_cost_usd="0",
                total_cost_usd="0.001",
            )
        )


def test_exact_charge_rejects_invented_or_inconsistent_legacy_cost_projections() -> None:
    receipt_fields = _charge_fields()
    receipt_fields.update(
        {
            "charge_source": "provider_receipt",
            "charge_source_reference": "receipt-7",
            "rate_card_id": None,
        }
    )
    rate_card_event = LlmUsageOutboxPayload.decode(
        _payload(
            input_cost_usd="0.001",
            output_cost_usd="0.002",
            cached_cost_usd="0",
            cache_write_cost_usd="0",
            total_cost_usd="0.003",
            **_charge_fields(),
        )
    )
    assert rate_card_event.execution_charge is not None
    receipt = ExecutionCharge(
        source="provider_receipt",
        lines=rate_card_event.execution_charge.lines,
        total=Decimal("0.003"),
        source_reference="receipt-7",
    )
    receipt_fields["charge_digest"] = receipt.digest

    with pytest.raises(ValueError, match="cannot invent allocated component costs"):
        LlmUsageOutboxPayload.decode(_payload(total_cost_usd="0.003", **receipt_fields))
    with pytest.raises(ValueError, match="component costs must sum"):
        LlmUsageOutboxPayload.decode(
            _payload(
                input_cost_usd="0.001",
                output_cost_usd="0.001",
                cached_cost_usd="0",
                cache_write_cost_usd="0",
                total_cost_usd="0.003",
                **_charge_fields(),
            )
        )


def test_failed_execution_can_retain_authoritative_exact_charge() -> None:
    usage_event = LlmUsageOutboxPayload.decode(
        _payload(
            success=False,
            error_type="ProviderBatchFailed",
            input_cost_usd="0.001",
            output_cost_usd="0.002",
            cached_cost_usd="0",
            cache_write_cost_usd="0",
            total_cost_usd="0.003",
            **_charge_fields(),
        )
    )

    assert usage_event.success is False
    assert usage_event.execution_charge is not None
    assert usage_event.execution_charge.total == Decimal("0.003")


@pytest.mark.parametrize("version", [None, -1, 2, True, "1"])
def test_accounting_contract_rejects_unknown_or_malformed_versions(version: object) -> None:
    with pytest.raises(ValueError, match="accounting_contract_version"):
        LlmUsageOutboxPayload.decode(_payload(accounting_contract_version=version))


def test_rate_card_charge_requires_matching_rate_card_identity() -> None:
    with pytest.raises(ValueError, match="rate_card_id must equal"):
        LlmUsageOutboxPayload.decode(_payload(total_cost_usd="0.003", **_charge_fields(rate_card_id=None)))

    with pytest.raises(ValueError, match="rate_card_id must equal"):
        LlmUsageOutboxPayload.decode(
            _payload(total_cost_usd="0.003", **_charge_fields(rate_card_id="different-rate-card"))
        )


def test_provider_receipt_charge_rejects_rate_card_identity() -> None:
    fields = _charge_fields()
    fields.update(
        {
            "charge_source": "provider_receipt",
            "charge_source_reference": "receipt-7",
            "rate_card_id": None,
        }
    )
    fields.pop("charge_digest")
    # Build the provider-receipt digest from the already validated exact lines.
    rate_card_event = LlmUsageOutboxPayload.decode(
        _payload(
            input_cost_usd="0.001",
            output_cost_usd="0.002",
            cached_cost_usd="0",
            cache_write_cost_usd="0",
            total_cost_usd="0.003",
            **_charge_fields(),
        )
    )
    assert rate_card_event.execution_charge is not None
    receipt = ExecutionCharge(
        source="provider_receipt",
        lines=rate_card_event.execution_charge.lines,
        total=Decimal("0.003"),
        source_reference="receipt-7",
    )
    fields["charge_digest"] = receipt.digest

    receipt_costs = {
        "input_cost_usd": "0",
        "output_cost_usd": "0",
        "cached_cost_usd": "0",
        "cache_write_cost_usd": "0",
        "total_cost_usd": "0.003",
    }
    usage_event = LlmUsageOutboxPayload.decode(_payload(**receipt_costs, **fields))
    assert usage_event.rate_card_id is None

    with pytest.raises(ValueError, match="rate_card_id must be absent"):
        LlmUsageOutboxPayload.decode(_payload(**receipt_costs, **{**fields, "rate_card_id": "rate-card-v7"}))


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("input_cost_usd", float("nan")),
        ("output_cost_usd", float("nan")),
        ("cached_cost_usd", float("nan")),
        ("cache_write_cost_usd", float("nan")),
        ("total_cost_usd", float("nan")),
        ("input_cost_usd", float("inf")),
        ("input_cost_usd", float("-inf")),
    ],
)
def test_every_cost_rejects_non_finite_values(field_name: str, value: float) -> None:
    with pytest.raises(ValueError, match=field_name):
        LlmUsageOutboxPayload.decode(_payload(**{field_name: value}))


def test_legacy_float_cost_is_decimalized_without_binary_artifacts() -> None:
    usage_event = LlmUsageOutboxPayload.decode(_payload(total_cost_usd=0.123456789))

    assert usage_event.total_cost_usd == Decimal("0.123456789")
    assert usage_event.to_payload()["total_cost_usd"] == "0.123456789"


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
    ("field_name", "value"),
    [
        ("usage_event_key", ""),
        ("tenant_name", ""),
        ("provider", ""),
        ("model_name", ""),
        ("pricing_version", ""),
        ("usage_event_key", "   "),
        ("usage_event_key", " padded"),
        ("usage_event_key", "padded "),
    ],
)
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
    assert omitted.total_cost_usd == Decimal(0)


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
        budget_provider="fabrikam",
        budget_subject_type="hq_pool",
        budget_subject_id="hq-1",
        budget_subject_key="a" * 64,
        attribution_provider="fabrikam",
        attribution_subject_type="account",
        attribution_subject_id="account-2",
        attribution_subject_key="b" * 64,
        budget_period_start="2026-08-01",
        budget_policy_id="fabrikam-independent-account",
        budget_policy_version=3,
        budget_policy_digest="c" * 64,
        budget_operation_id=operation_id,
        budget_reporting_lineage=[{"subjectType": "hq", "subjectId": "hq-1"}],
        budget_context_snapshot={"provider": "fabrikam"},
        requested_model_name="chat-latest",
        resolved_model_name="bedrock/claude",
        served_model_name="bedrock/claude",
        operation_name="chat_completion",
        service_tier="priority",
    )

    usage_event = LlmUsageOutboxPayload.decode(payload)

    expected_payload = dict(payload)
    for field_name in (
        "input_cost_usd",
        "output_cost_usd",
        "cached_cost_usd",
        "cache_write_cost_usd",
        "total_cost_usd",
    ):
        expected_payload[field_name] = str(Decimal(str(payload[field_name])))
    expected_payload["usage_event_digest"] = usage_event.usage_event_digest
    assert usage_event.to_payload() == expected_payload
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
async def test_enqueue_index_and_handler_use_identical_codec_projections(monkeypatch) -> None:
    monkeypatch.setattr(outbox_handlers, "get_current_tenant", lambda: "tenant-a")
    payload = _payload(cached_cost_usd=0, cache_write_cost_usd=0, total_cost_usd=0.003, **_charge_fields())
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


@pytest.mark.asyncio
async def test_handler_propagates_the_canonical_writer_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(outbox_handlers, "get_current_tenant", lambda: "tenant-a")
    conflict = LlmUsageEventConflict("different exact charge")
    writer = AsyncMock(side_effect=conflict)
    monkeypatch.setattr(outbox_handlers, "insert_llm_usage_event_in_session", writer)

    with pytest.raises(LlmUsageEventConflict, match="different exact charge"):
        await outbox_handlers._record_llm_usage(_payload(), session=_CapturingSession())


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


def test_card_priced_ceiling_keeps_its_allocation_and_names_the_card() -> None:
    """A ceiling priced from the captured card stays allocated and names the card."""
    exact = LlmUsageOutboxPayload.decode(
        _payload(
            input_cost_usd="0.001",
            output_cost_usd="0.002",
            cached_cost_usd="0",
            cache_write_cost_usd="0",
            total_cost_usd="0.003",
            **_charge_fields(),
        )
    )
    assert exact.execution_charge is not None
    ceiling = as_estimated_ceiling(exact.execution_charge)
    ceiling_fields = _charge_fields(charge_source="estimated_ceiling", charge_digest=ceiling.digest)

    usage_event = LlmUsageOutboxPayload.decode(
        _payload(
            success=False,
            error_type="StreamIdleTimeout",
            input_cost_usd="0.001",
            output_cost_usd="0.002",
            cached_cost_usd="0",
            cache_write_cost_usd="0",
            total_cost_usd="0.003",
            **ceiling_fields,
        )
    )

    assert usage_event.execution_charge is not None
    assert usage_event.execution_charge.source == "estimated_ceiling"
    assert usage_event.rate_card_id == "rate-card-v7"
    assert usage_event.total_cost_usd == Decimal("0.003")

    with pytest.raises(ValueError, match="rate_card_id must equal the execution charge source_reference"):
        LlmUsageOutboxPayload.decode(
            _payload(
                input_cost_usd="0.001",
                output_cost_usd="0.002",
                cached_cost_usd="0",
                cache_write_cost_usd="0",
                total_cost_usd="0.003",
                **{**ceiling_fields, "rate_card_id": "another-card"},
            )
        )


def test_request_total_ceiling_carries_no_invented_allocation() -> None:
    """A reservation-basis ceiling has no card and no per-meter allocation."""
    charge = request_ceiling_charge(
        amount=Decimal("0.25"),
        reference="budget_reservation:usage_evt_01",
        dimensions={"model_name": "openai/gpt-5.4"},
    )
    ceiling_fields = _charge_fields(
        billable_line_items=[charge.lines[0].to_payload()],
        charge_source="estimated_ceiling",
        charge_source_reference=charge.source_reference,
        charge_digest=charge.digest,
        rate_card_id=None,
    )

    usage_event = LlmUsageOutboxPayload.decode(
        _payload(
            success=False,
            error_type="ProviderDispatchAttemptStale",
            input_cost_usd="0",
            output_cost_usd="0",
            cached_cost_usd="0",
            cache_write_cost_usd="0",
            total_cost_usd="0.25",
            **ceiling_fields,
        )
    )

    assert usage_event.execution_charge is not None
    assert usage_event.execution_charge.source == "estimated_ceiling"
    assert usage_event.rate_card_id is None
    assert usage_event.total_cost_usd == Decimal("0.25")

    with pytest.raises(ValueError, match="cannot invent allocated component costs"):
        LlmUsageOutboxPayload.decode(
            _payload(
                success=False,
                input_cost_usd="0.25",
                total_cost_usd="0.25",
                **ceiling_fields,
            )
        )


def test_rate_card_charge_must_use_rates_from_its_snapshot() -> None:
    snapshot = AttemptPriceSnapshot(
        provider="openai",
        model_name="openai/gpt-5.4",
        operation="chat_completion",
        currency="USD",
        pricing_source="repository-catalog",
        source_reference="rate-card-v7",
        source_version="2026-09-01",
        source_effective_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
        source_digest="a" * 64,
        request_dimensions={"service_tier": "standard"},
        rates=(
            AttemptPriceRate(
                meter="input_tokens",
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=Decimal("10"),
                rate_entry_id="rate-input",
                dimensions={"service_tier": "standard"},
            ),
            AttemptPriceRate(
                meter="output_tokens",
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=Decimal("99"),
                rate_entry_id="rate-output-snapshot",
                dimensions={"service_tier": "standard"},
            ),
        ),
        conservative=True,
        ceiling_usd=Decimal("0.1"),
    )

    with pytest.raises(ValueError, match="rate absent from its price snapshot"):
        LlmUsageOutboxPayload.decode(
            _payload(
                input_cost_usd="0.001",
                output_cost_usd="0.002",
                cached_cost_usd="0",
                cache_write_cost_usd="0",
                total_cost_usd="0.003",
                price_snapshot=snapshot.to_payload(),
                price_snapshot_digest=snapshot.digest,
                **_charge_fields(rate_card_id=None),
            )
        )


def test_rate_card_charge_must_use_the_captured_rate_entry_id() -> None:
    snapshot = AttemptPriceSnapshot(
        provider="openai",
        model_name="openai/gpt-5.4",
        operation="chat_completion",
        currency="USD",
        pricing_source="repository-catalog",
        source_reference="rate-card-v7",
        source_version="2026-09-01",
        source_effective_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
        source_digest="a" * 64,
        request_dimensions={"service_tier": "standard"},
        rates=(
            AttemptPriceRate(
                meter="input_tokens",
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=Decimal("10"),
                rate_entry_id="captured-input-rate",
                dimensions={"service_tier": "standard"},
            ),
        ),
        conservative=True,
        ceiling_usd=Decimal("0.1"),
    )
    forged_line = BillableLineItem(
        meter="input_tokens",
        quantity=Decimal("100"),
        unit="token",
        unit_size=Decimal("1000000"),
        unit_price=Decimal("10"),
        amount=Decimal("0.001"),
        rate_entry_id="different-rate-with-the-same-price",
        dimensions={"service_tier": "standard"},
    )
    forged_charge = ExecutionCharge(
        source="rate_card",
        source_reference="rate-card-v7",
        lines=(forged_line,),
        total=Decimal("0.001"),
    )

    with pytest.raises(ValueError, match="rate absent from its price snapshot"):
        LlmUsageOutboxPayload.decode(
            _payload(
                input_cost_usd="0.001",
                output_cost_usd="0",
                cached_cost_usd="0",
                cache_write_cost_usd="0",
                total_cost_usd="0.001",
                price_snapshot=snapshot.to_payload(),
                price_snapshot_digest=snapshot.digest,
                **_charge_fields(
                    billable_line_items=[forged_line.to_payload()],
                    charge_digest=forged_charge.digest,
                    rate_card_id=None,
                ),
            )
        )


@pytest.mark.parametrize(
    ("overrides", "message"),
    (
        ({"provider": "anthropic"}, "provider must match"),
        ({"model_name": "anthropic/claude-sonnet-4"}, "model_name must match"),
    ),
)
def test_price_snapshot_must_match_usage_event_identity(overrides: dict[str, Any], message: str) -> None:
    snapshot = AttemptPriceSnapshot(
        provider="openai",
        model_name="openai/gpt-5.4",
        operation="chat_completion",
        currency="USD",
        pricing_source="repository-catalog",
        source_reference="rate-card-v7",
        source_version="2026-09-01",
        source_effective_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
        source_digest="a" * 64,
        request_dimensions={"service_tier": "standard"},
        rates=(
            AttemptPriceRate(
                meter="input_tokens",
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=Decimal("10"),
                rate_entry_id="rate-input",
                dimensions={"service_tier": "standard"},
            ),
            AttemptPriceRate(
                meter="output_tokens",
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=Decimal("100"),
                rate_entry_id="rate-output",
                dimensions={"service_tier": "standard"},
            ),
        ),
        conservative=True,
        ceiling_usd=Decimal("0.1"),
    )

    event_overrides = {
        "input_cost_usd": "0.001",
        "output_cost_usd": "0.002",
        "cached_cost_usd": "0",
        "cache_write_cost_usd": "0",
        "total_cost_usd": "0.003",
        "operation_name": "chat_completion",
        "price_snapshot": snapshot.to_payload(),
        "price_snapshot_digest": snapshot.digest,
        **_charge_fields(),
        **overrides,
    }
    with pytest.raises(ValueError, match=message):
        LlmUsageOutboxPayload.decode(_payload(**event_overrides))


def test_usage_operation_remains_distinct_from_snapshot_pricing_operation() -> None:
    snapshot = AttemptPriceSnapshot(
        provider="openai",
        model_name="openai/gpt-5.4",
        operation="chat_completion",
        currency="USD",
        pricing_source="repository-catalog",
        source_reference="rate-card-v7",
        source_version="2026-09-01",
        source_effective_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
        source_digest="a" * 64,
        request_dimensions={"service_tier": "standard"},
        rates=(
            AttemptPriceRate(
                meter="input_tokens",
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=Decimal("10"),
                rate_entry_id="rate-input",
                dimensions={"service_tier": "standard"},
            ),
            AttemptPriceRate(
                meter="output_tokens",
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=Decimal("100"),
                rate_entry_id="rate-output",
                dimensions={"service_tier": "standard"},
            ),
        ),
        conservative=True,
        ceiling_usd=Decimal("0.1"),
    )

    event = LlmUsageOutboxPayload.decode(
        _payload(
            input_cost_usd="0.001",
            output_cost_usd="0.002",
            cached_cost_usd="0",
            cache_write_cost_usd="0",
            total_cost_usd="0.003",
            operation_name="responses_api",
            price_snapshot=snapshot.to_payload(),
            price_snapshot_digest=snapshot.digest,
            **_charge_fields(),
        )
    )

    assert event.operation_name == "responses_api"
    assert event.price_snapshot is not None
    assert event.price_snapshot.operation == "chat_completion"


def test_snapshot_backed_request_ceiling_is_bound_to_snapshot_amount_and_digest() -> None:
    snapshot = AttemptPriceSnapshot(
        provider="openai",
        model_name="openai/gpt-5.4",
        operation="chat_completion",
        currency="USD",
        pricing_source="repository-catalog",
        source_reference="rate-card-v7",
        source_version="2026-09-01",
        source_effective_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
        source_digest="a" * 64,
        request_dimensions={"service_tier": "standard"},
        rates=(
            AttemptPriceRate(
                meter="input_tokens",
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=Decimal("10"),
                rate_entry_id="rate-input",
                dimensions={"service_tier": "standard"},
            ),
        ),
        conservative=True,
        ceiling_usd=Decimal("0.25"),
    )
    reference = f"attempt_price_snapshot:{snapshot.digest}"
    charge = request_ceiling_charge(
        amount=Decimal("0.25"),
        reference=reference,
        dimensions={"provider": "openai", "model_name": "openai/gpt-5.4", "operation": "chat_completion"},
    )
    fields = _charge_fields(
        billable_line_items=[charge.lines[0].to_payload()],
        charge_source="estimated_ceiling",
        charge_source_reference=reference,
        charge_digest=charge.digest,
        rate_card_id=None,
    )

    accepted = LlmUsageOutboxPayload.decode(
        _payload(
            success=False,
            total_cost_usd="0.25",
            input_cost_usd="0",
            output_cost_usd="0",
            cached_cost_usd="0",
            cache_write_cost_usd="0",
            operation_name="chat_completion",
            price_snapshot=snapshot.to_payload(),
            price_snapshot_digest=snapshot.digest,
            **fields,
        )
    )
    assert accepted.total_cost_usd == snapshot.ceiling_usd

    inflated = request_ceiling_charge(
        amount=Decimal("999"),
        reference=reference,
        dimensions={"provider": "openai", "model_name": "openai/gpt-5.4", "operation": "chat_completion"},
    )
    with pytest.raises(ValueError, match="must equal its price snapshot ceiling"):
        LlmUsageOutboxPayload.decode(
            _payload(
                success=False,
                total_cost_usd="999",
                input_cost_usd="0",
                output_cost_usd="0",
                cached_cost_usd="0",
                cache_write_cost_usd="0",
                operation_name="chat_completion",
                price_snapshot=snapshot.to_payload(),
                price_snapshot_digest=snapshot.digest,
                **_charge_fields(
                    billable_line_items=[inflated.lines[0].to_payload()],
                    charge_source="estimated_ceiling",
                    charge_source_reference=reference,
                    charge_digest=inflated.digest,
                    rate_card_id=None,
                ),
            )
        )

    wrong_reference = request_ceiling_charge(
        amount=Decimal("0.25"),
        reference="budget_reservation:usage_evt_01",
        dimensions={"provider": "openai", "model_name": "openai/gpt-5.4", "operation": "chat_completion"},
    )
    with pytest.raises(ValueError, match="must reference its price snapshot digest"):
        LlmUsageOutboxPayload.decode(
            _payload(
                success=False,
                total_cost_usd="0.25",
                input_cost_usd="0",
                output_cost_usd="0",
                cached_cost_usd="0",
                cache_write_cost_usd="0",
                operation_name="chat_completion",
                price_snapshot=snapshot.to_payload(),
                price_snapshot_digest=snapshot.digest,
                **_charge_fields(
                    billable_line_items=[wrong_reference.lines[0].to_payload()],
                    charge_source="estimated_ceiling",
                    charge_source_reference=wrong_reference.source_reference,
                    charge_digest=wrong_reference.digest,
                    rate_card_id=None,
                ),
            )
        )


def test_card_backed_estimated_ceiling_allows_only_synthetic_lines_without_rate_entry_ids() -> None:
    snapshot = AttemptPriceSnapshot(
        provider="openai",
        model_name="openai/gpt-5.4",
        operation="chat_completion",
        currency="USD",
        pricing_source="repository-catalog",
        source_reference="rate-card-v7",
        source_version="2026-09-01",
        source_effective_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
        source_digest="a" * 64,
        request_dimensions={"service_tier": "default"},
        rates=(
            AttemptPriceRate(
                meter="input_tokens",
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=Decimal("10"),
                rate_entry_id="captured-standard-input",
                dimensions={"service_tier": "default", "long_context_tier": "standard"},
            ),
            AttemptPriceRate(
                meter="input_tokens",
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=Decimal("20"),
                rate_entry_id="captured-long-input",
                dimensions={"service_tier": "default", "long_context_tier": "above_200000_tokens"},
            ),
        ),
        conservative=True,
        ceiling_usd=Decimal("0.1"),
    )
    exact_input = BillableLineItem(
        meter="input_tokens",
        quantity=Decimal("100"),
        unit="token",
        unit_size=Decimal("1000000"),
        unit_price=Decimal("10"),
        amount=Decimal("0.001"),
        rate_entry_id="captured-standard-input",
        dimensions={"service_tier": "default", "long_context_tier": "standard"},
    )
    synthetic_cache_ceiling = BillableLineItem(
        meter="cache_write_input_tokens",
        quantity=Decimal("100"),
        unit="token",
        unit_size=Decimal("1000000"),
        unit_price=Decimal("20"),
        amount=Decimal("0.002"),
        dimensions={
            "service_tier": "default",
            "long_context_tier": "standard",
            "cache_ttl": "1h",
        },
    )
    charge = ExecutionCharge(
        source="estimated_ceiling",
        source_reference="rate-card-v7",
        lines=(exact_input, synthetic_cache_ceiling),
        total=Decimal("0.003"),
    )
    fields = _charge_fields(
        billable_line_items=[exact_input.to_payload(), synthetic_cache_ceiling.to_payload()],
        charge_source="estimated_ceiling",
        charge_digest=charge.digest,
    )

    usage_event = LlmUsageOutboxPayload.decode(
        _payload(
            success=False,
            error_type="ProviderReceiptUnavailable",
            input_cost_usd="0.001",
            output_cost_usd="0",
            cached_cost_usd="0",
            cache_write_cost_usd="0.002",
            total_cost_usd="0.003",
            price_snapshot=snapshot.to_payload(),
            price_snapshot_digest=snapshot.digest,
            **fields,
        )
    )

    assert usage_event.execution_charge is not None
    assert usage_event.execution_charge.source == "estimated_ceiling"

    inflated_cache_ceiling = BillableLineItem(
        meter=synthetic_cache_ceiling.meter,
        quantity=synthetic_cache_ceiling.quantity,
        unit=synthetic_cache_ceiling.unit,
        unit_size=synthetic_cache_ceiling.unit_size,
        unit_price=Decimal("30"),
        amount=Decimal("0.003"),
        dimensions=synthetic_cache_ceiling.dimensions,
    )
    inflated_cache_charge = ExecutionCharge(
        source="estimated_ceiling",
        source_reference="rate-card-v7",
        lines=(exact_input, inflated_cache_ceiling),
        total=Decimal("0.004"),
    )
    with pytest.raises(ValueError, match="rate absent from its price snapshot"):
        LlmUsageOutboxPayload.decode(
            _payload(
                success=False,
                error_type="ProviderReceiptUnavailable",
                input_cost_usd="0.001",
                output_cost_usd="0",
                cached_cost_usd="0",
                cache_write_cost_usd="0.003",
                total_cost_usd="0.004",
                price_snapshot=snapshot.to_payload(),
                price_snapshot_digest=snapshot.digest,
                **_charge_fields(
                    billable_line_items=[exact_input.to_payload(), inflated_cache_ceiling.to_payload()],
                    charge_source="estimated_ceiling",
                    charge_digest=inflated_cache_charge.digest,
                ),
            )
        )

    inflated_input_ceiling = BillableLineItem(
        meter=exact_input.meter,
        quantity=exact_input.quantity,
        unit=exact_input.unit,
        unit_size=exact_input.unit_size,
        unit_price=Decimal("10000"),
        amount=Decimal("1"),
        dimensions=exact_input.dimensions,
    )
    inflated_charge = ExecutionCharge(
        source="estimated_ceiling",
        source_reference="rate-card-v7",
        lines=(inflated_input_ceiling,),
        total=Decimal("1"),
    )
    with pytest.raises(ValueError, match="rate absent from its price snapshot"):
        LlmUsageOutboxPayload.decode(
            _payload(
                success=False,
                error_type="ProviderReceiptUnavailable",
                input_cost_usd="1",
                output_cost_usd="0",
                cached_cost_usd="0",
                cache_write_cost_usd="0",
                total_cost_usd="1",
                price_snapshot=snapshot.to_payload(),
                price_snapshot_digest=snapshot.digest,
                **_charge_fields(
                    billable_line_items=[inflated_input_ceiling.to_payload()],
                    charge_source="estimated_ceiling",
                    charge_digest=inflated_charge.digest,
                ),
            )
        )

    forged_cache_ceiling = BillableLineItem(
        meter=synthetic_cache_ceiling.meter,
        quantity=synthetic_cache_ceiling.quantity,
        unit=synthetic_cache_ceiling.unit,
        unit_size=synthetic_cache_ceiling.unit_size,
        unit_price=synthetic_cache_ceiling.unit_price,
        amount=synthetic_cache_ceiling.amount,
        rate_entry_id="forged-rate-entry",
        dimensions=synthetic_cache_ceiling.dimensions,
    )
    forged_charge = ExecutionCharge(
        source="estimated_ceiling",
        source_reference="rate-card-v7",
        lines=(exact_input, forged_cache_ceiling),
        total=Decimal("0.003"),
    )
    with pytest.raises(ValueError, match="rate absent from its price snapshot"):
        LlmUsageOutboxPayload.decode(
            _payload(
                success=False,
                error_type="ProviderReceiptUnavailable",
                input_cost_usd="0.001",
                output_cost_usd="0",
                cached_cost_usd="0",
                cache_write_cost_usd="0.002",
                total_cost_usd="0.003",
                price_snapshot=snapshot.to_payload(),
                price_snapshot_digest=snapshot.digest,
                **_charge_fields(
                    billable_line_items=[exact_input.to_payload(), forged_cache_ceiling.to_payload()],
                    charge_source="estimated_ceiling",
                    charge_digest=forged_charge.digest,
                ),
            )
        )


def test_new_charge_needs_no_deployment_identity_and_retains_historical_identity():
    for identity in (None, "historical-installation"):
        raw = _payload(
            input_cost_usd="0.001",
            output_cost_usd="0.002",
            cached_cost_usd="0",
            cache_write_cost_usd="0",
            total_cost_usd="0.003",
            **_charge_fields(installation_id=identity),
        )
        event = LlmUsageOutboxPayload.decode(raw)
        assert event.installation_id == identity
        assert event.to_payload().get("installation_id") == identity
