from datetime import datetime, timezone
from decimal import Decimal

import pytest

from framework.billing.usage_adjustments import LlmUsageAdjustment

pytestmark = pytest.mark.unit


def test_adjustment_round_trip_is_linked_attributed_and_digest_protected() -> None:
    adjustment = LlmUsageAdjustment(
        adjustment_key="support-credit:case-42",
        usage_event_id="11111111-1111-4111-8111-111111111111",
        amount_usd=Decimal("-0.125"),
        actor_id="auth0|operator-1",
        reason="Provider refunded the duplicated request",
        created_at=datetime(2026, 9, 4, tzinfo=timezone.utc),
        metadata={"provider_case": "case-42"},
    )

    restored = LlmUsageAdjustment.from_payload(adjustment.to_payload())

    assert restored == adjustment
    assert restored.digest == adjustment.digest
    assert restored.amount_usd == Decimal("-0.125")


def test_adjustment_rejects_zero_amount_and_missing_audit_reason() -> None:
    base = {
        "adjustment_key": "credit-1",
        "usage_event_id": "11111111-1111-4111-8111-111111111111",
        "actor_id": "auth0|operator-1",
        "reason": "Approved correction",
        "created_at": datetime(2026, 9, 4, tzinfo=timezone.utc),
    }

    with pytest.raises(ValueError, match="non-zero"):
        LlmUsageAdjustment(amount_usd=Decimal(0), **base)
    with pytest.raises(ValueError, match="reason"):
        LlmUsageAdjustment(amount_usd=Decimal("1"), **{**base, "reason": ""})


def test_adjustment_digest_rejects_in_place_rewriting() -> None:
    adjustment = LlmUsageAdjustment(
        adjustment_key="credit-1",
        usage_event_id="11111111-1111-4111-8111-111111111111",
        amount_usd=Decimal("-0.25"),
        actor_id="auth0|operator-1",
        reason="Approved correction",
        created_at=datetime(2026, 9, 4, tzinfo=timezone.utc),
    )
    payload = adjustment.to_payload()
    payload["amount_usd"] = "-99"

    with pytest.raises(ValueError, match="digest"):
        LlmUsageAdjustment.from_payload(payload)


def test_adjustment_metadata_cannot_drift_after_digest_is_computed() -> None:
    source_metadata = {"provider_case": "case-42", "labels": ["refund"]}
    adjustment = LlmUsageAdjustment(
        adjustment_key="credit-1",
        usage_event_id="11111111-1111-4111-8111-111111111111",
        amount_usd=Decimal("-0.25"),
        actor_id="auth0|operator-1",
        reason="Approved correction",
        created_at=datetime(2026, 9, 4, tzinfo=timezone.utc),
        metadata=source_metadata,
    )

    source_metadata["provider_case"] = "rewritten"
    payload = adjustment.to_payload()
    payload["metadata"]["provider_case"] = "also-rewritten"

    assert adjustment.to_payload()["metadata"] == {
        "provider_case": "case-42",
        "labels": ["refund"],
    }
    assert LlmUsageAdjustment.from_payload(adjustment.to_payload()) == adjustment


def test_adjustment_metadata_rejects_non_string_keys_before_json_coercion() -> None:
    with pytest.raises(TypeError, match="canonical JSON mapping keys must be strings"):
        LlmUsageAdjustment(
            adjustment_key="credit-1",
            usage_event_id="11111111-1111-4111-8111-111111111111",
            amount_usd=Decimal("-0.25"),
            actor_id="auth0|operator-1",
            reason="Approved correction",
            created_at=datetime(2026, 9, 4, tzinfo=timezone.utc),
            metadata={"nested": {1: "silently-coerced-without-validation"}},
        )


@pytest.mark.parametrize(
    ("field_name", "value", "message"),
    (
        ("usage_event_id", "{11111111-1111-4111-8111-111111111111}", "canonical UUID"),
        ("amount_usd", "-0.250", "canonical decimal"),
        ("amount_usd", -0.25, "canonical decimal"),
        ("created_at", "2026-09-04 00:00:00+00:00", "canonical UTC"),
    ),
)
def test_adjustment_wire_payload_rejects_noncanonical_values(field_name: str, value: object, message: str) -> None:
    adjustment = LlmUsageAdjustment(
        adjustment_key="credit-1",
        usage_event_id="11111111-1111-4111-8111-111111111111",
        amount_usd=Decimal("-0.25"),
        actor_id="auth0|operator-1",
        reason="Approved correction",
        created_at=datetime(2026, 9, 4, tzinfo=timezone.utc),
    )
    payload = adjustment.to_payload()
    payload[field_name] = value

    with pytest.raises(ValueError, match=message):
        LlmUsageAdjustment.from_payload(payload)
