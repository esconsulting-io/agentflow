"""Append-only corrections linked to immutable LLM usage events."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
from types import MappingProxyType
from typing import Any, Mapping
import uuid

import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError

from agentflow_core.budget.funder_delivery import append_funder_adjustment_in_session
from agentflow_core.database._sqlstate import constraint_name
from agentflow_core.usage_contracts.canonical_json import canonical_json_digest, validate_canonical_json_keys
from agentflow_core.usage_contracts.execution_charges import require_exact_string
from agentflow_core.utils.decimal_format import canonical_decimal

USAGE_ADJUSTMENT_SCHEMA = "agentflow.llm_usage_adjustment.v1"


def _amount(value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, str)):
        raise ValueError("amount_usd must be an exact non-zero decimal")
    try:
        amount = value if isinstance(value, Decimal) else Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("amount_usd must be an exact non-zero decimal") from exc
    if not amount.is_finite() or amount == 0:
        raise ValueError("amount_usd must be an exact non-zero decimal")
    return amount


def _canonical_payload_amount(value: object) -> Decimal:
    if type(value) is not str:
        raise ValueError("amount_usd must be a canonical decimal string")
    amount = _amount(value)
    if canonical_decimal(amount) != value:
        raise ValueError("amount_usd must be a canonical decimal string")
    return amount


def _freeze_json(value: Any) -> Any:
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze_json(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze_json(item) for item in value)
    return value


def _thaw_json(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw_json(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw_json(item) for item in value]
    return value


@dataclass(frozen=True, slots=True)
class LlmUsageAdjustment:
    adjustment_key: str
    usage_event_id: str
    amount_usd: Decimal
    actor_id: str
    reason: str
    created_at: datetime
    metadata: Mapping[str, Any] = field(default_factory=dict)
    currency: str = "USD"
    digest: str = field(init=False)

    def __post_init__(self) -> None:
        for field_name in ("adjustment_key", "actor_id", "reason"):
            object.__setattr__(self, field_name, require_exact_string(getattr(self, field_name), field_name=field_name))
        try:
            normalized_event_id = str(uuid.UUID(self.usage_event_id))
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError("usage_event_id must be a UUID") from exc
        object.__setattr__(self, "usage_event_id", normalized_event_id)
        object.__setattr__(self, "amount_usd", _amount(self.amount_usd))
        if self.currency != "USD":
            raise ValueError("currency must be exactly USD")
        if not isinstance(self.created_at, datetime) or self.created_at.tzinfo is None:
            raise ValueError("created_at must be timezone-aware")
        object.__setattr__(self, "created_at", self.created_at.astimezone(timezone.utc))
        if not isinstance(self.metadata, Mapping):
            raise TypeError("metadata must be a mapping")
        thawed_metadata = _thaw_json(self.metadata)
        validate_canonical_json_keys(thawed_metadata)
        metadata = json.loads(json.dumps(thawed_metadata, allow_nan=False))
        object.__setattr__(self, "metadata", _freeze_json(metadata))
        object.__setattr__(self, "digest", canonical_json_digest(self._payload_without_digest()))

    def _payload_without_digest(self) -> dict[str, Any]:
        return {
            "schema": USAGE_ADJUSTMENT_SCHEMA,
            "adjustment_key": self.adjustment_key,
            "usage_event_id": self.usage_event_id,
            "amount_usd": canonical_decimal(self.amount_usd),
            "currency": self.currency,
            "actor_id": self.actor_id,
            "reason": self.reason,
            "created_at": self.created_at.isoformat(timespec="microseconds"),
            "metadata": _thaw_json(self.metadata),
        }

    def to_payload(self) -> dict[str, Any]:
        return {**self._payload_without_digest(), "digest": self.digest}

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> LlmUsageAdjustment:
        expected = {
            "schema",
            "adjustment_key",
            "usage_event_id",
            "amount_usd",
            "currency",
            "actor_id",
            "reason",
            "created_at",
            "metadata",
            "digest",
        }
        if set(payload) != expected or payload.get("schema") != USAGE_ADJUSTMENT_SCHEMA:
            raise ValueError("usage adjustment has missing, unknown, or invalid fields")
        try:
            created_at = datetime.fromisoformat(payload["created_at"])
        except (TypeError, ValueError) as exc:
            raise ValueError("created_at must be an ISO timestamp") from exc
        raw_event_id = payload["usage_event_id"]
        try:
            canonical_event_id = str(uuid.UUID(raw_event_id))
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError("usage_event_id must be a canonical UUID string") from exc
        if canonical_event_id != raw_event_id:
            raise ValueError("usage_event_id must be a canonical UUID string")
        if (
            created_at.utcoffset() != timezone.utc.utcoffset(created_at)
            or created_at.isoformat(timespec="microseconds") != payload["created_at"]
        ):
            raise ValueError("created_at must be a canonical UTC ISO timestamp")
        adjustment = cls(
            adjustment_key=payload["adjustment_key"],
            usage_event_id=payload["usage_event_id"],
            amount_usd=_canonical_payload_amount(payload["amount_usd"]),
            currency=payload["currency"],
            actor_id=payload["actor_id"],
            reason=payload["reason"],
            created_at=created_at,
            metadata=payload["metadata"],
        )
        if payload["digest"] != adjustment.digest:
            raise ValueError("usage adjustment digest does not match its content")
        return adjustment


class LlmUsageAdjustmentConflict(RuntimeError):
    """An idempotency key already names a different correction."""


class LlmUsageAdjustmentRejected(RuntimeError):
    """A correction would violate the usage ledger's accounting invariants."""


async def insert_llm_usage_adjustment_in_session(session: Any, adjustment: LlmUsageAdjustment) -> bool:
    """Append one correction, returning false for an identical retry."""

    adjustment_payload = adjustment.to_payload()
    try:
        inserted = await session.execute(
            sa.text(
                """
                INSERT INTO llm_usage_adjustments (
                    adjustment_key, usage_event_id, amount_usd, currency, actor_id,
                    reason, metadata, adjustment_digest, created_at
                )
                VALUES (
                    :adjustment_key, :usage_event_id, :amount_usd, :currency, :actor_id,
                    :reason, CAST(:metadata AS jsonb), :adjustment_digest, :created_at
                )
                ON CONFLICT (adjustment_key) DO NOTHING
                RETURNING adjustment_key
                """
            ),
            {
                "adjustment_key": adjustment.adjustment_key,
                "usage_event_id": uuid.UUID(adjustment.usage_event_id),
                "amount_usd": adjustment.amount_usd,
                "currency": adjustment.currency,
                "actor_id": adjustment.actor_id,
                "reason": adjustment.reason,
                "metadata": json.dumps(
                    adjustment_payload["metadata"],
                    allow_nan=False,
                    separators=(",", ":"),
                    sort_keys=True,
                ),
                "adjustment_digest": adjustment.digest,
                "created_at": adjustment.created_at,
            },
        )
    except DBAPIError as exc:
        rejection = constraint_name(exc)
        if rejection in {
            "llm_usage_adjustments_budget_counter_unsupported",
            "llm_usage_adjustments_current_contract_check",
            "llm_usage_adjustments_funder_binding",
            "llm_usage_adjustments_nonnegative_effective_cost",
        }:
            raise LlmUsageAdjustmentRejected(
                f"usage adjustment {adjustment.adjustment_key!r} violates accounting invariant {rejection!r}"
            ) from exc
        raise
    if inserted.scalar_one_or_none() is not None:
        await append_funder_adjustment_in_session(session, adjustment)
        return True
    existing_digest = await session.scalar(
        sa.text("SELECT adjustment_digest FROM llm_usage_adjustments WHERE adjustment_key = :adjustment_key"),
        {"adjustment_key": adjustment.adjustment_key},
    )
    if existing_digest != adjustment.digest:
        raise LlmUsageAdjustmentConflict(
            f"adjustment_key {adjustment.adjustment_key!r} is already bound to another correction"
        )
    return False


__all__ = [
    "LlmUsageAdjustment",
    "LlmUsageAdjustmentConflict",
    "LlmUsageAdjustmentRejected",
    "USAGE_ADJUSTMENT_SCHEMA",
    "insert_llm_usage_adjustment_in_session",
]
