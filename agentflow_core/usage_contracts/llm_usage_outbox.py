"""Strict durable payload contract for per-call LLM usage accounting."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import math
from typing import Any, Literal, Mapping, cast
import uuid

from agentflow_core.database.closed_vocabularies import USAGE_PRINCIPAL_TYPE_VALUES
from agentflow_core.usage_contracts.attempt_price_snapshot import AttemptPriceSnapshot
from agentflow_core.usage_contracts.canonical_json import canonical_json_digest
from agentflow_core.usage_contracts.execution_charges import BillableLineItem, ExecutionCharge
from agentflow_core.utils.validation import is_exact_str

UsagePrincipalType = Literal["human", "service", "system"]

CURRENT_ACCOUNTING_CONTRACT_VERSION = 1
_USAGE_PRINCIPAL_TYPES = frozenset(USAGE_PRINCIPAL_TYPE_VALUES)
_CHARGE_PAYLOAD_FIELDS = (
    "billable_line_items",
    "charge_source",
    "charge_currency",
    "charge_digest",
    "charge_source_reference",
)
_CHARGE_IDENTITY_FIELDS = (
    "installation_id",
    "billing_scope_id",
    "credential_version_id",
    "rate_card_id",
)
_PAYLOAD_KEYS = frozenset(
    {
        "usage_event_key",
        "created_at",
        "tenant_name",
        "user_id",
        "principal_type",
        "agent_id",
        "agent_name",
        "conversation_id",
        "call_id",
        "provider",
        "model_name",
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
        "pricing_version",
        "pricing_basis",
        "duration_ms",
        "success",
        "error_type",
        "metadata",
        "budget_provider",
        "budget_subject_type",
        "budget_subject_id",
        "budget_subject_key",
        "attribution_provider",
        "attribution_subject_type",
        "attribution_subject_id",
        "attribution_subject_key",
        "budget_period_start",
        "budget_policy_id",
        "budget_policy_version",
        "budget_policy_digest",
        "budget_operation_id",
        "budget_reporting_lineage",
        "budget_context_snapshot",
        "requested_model_name",
        "resolved_model_name",
        "served_model_name",
        "operation_name",
        "service_tier",
        "price_snapshot",
        "price_snapshot_digest",
        "usage_event_digest",
        "accounting_contract_version",
        *_CHARGE_PAYLOAD_FIELDS,
        *_CHARGE_IDENTITY_FIELDS,
    }
)
_REQUIRED_PAYLOAD_FIELDS = frozenset(
    {
        "usage_event_key",
        "tenant_name",
        "provider",
        "model_name",
        "pricing_version",
        "success",
    }
)
_BUDGET_PAYLOAD_FIELDS = (
    "budget_provider",
    "budget_subject_type",
    "budget_subject_id",
    "budget_subject_key",
    "attribution_provider",
    "attribution_subject_type",
    "attribution_subject_id",
    "attribution_subject_key",
    "budget_period_start",
    "budget_policy_id",
    "budget_policy_version",
    "budget_policy_digest",
    "budget_operation_id",
    "budget_reporting_lineage",
    "budget_context_snapshot",
    "requested_model_name",
    "resolved_model_name",
    "served_model_name",
    "operation_name",
    "service_tier",
)


def _require_unpadded_string(value: Any, field_name: str) -> str:
    if type(value) is not str or not is_exact_str(value):
        raise ValueError(f"record_llm_usage payload {field_name!r} must be a non-empty, unpadded string")
    return value


def _optional_unpadded_string(value: Any, field_name: str) -> str | None:
    if value is None:
        return None
    return _require_unpadded_string(value, field_name)


def _non_negative_int(value: Any, field_name: str, *, default: int | None = None) -> int | None:
    if value is None and default is not None:
        return default
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise ValueError(f"record_llm_usage payload {field_name!r} must be a non-negative int")
    return value


def _non_negative_cost(value: Any, field_name: str) -> Decimal:
    if value is None:
        return Decimal(0)
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, float, str)):
        raise ValueError(f"record_llm_usage payload {field_name!r} must be a finite non-negative number")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"record_llm_usage payload {field_name!r} must be a finite non-negative number")
    try:
        # Durable costs are always Decimal. ``str`` also prevents legacy float
        # payloads from leaking their binary representation into NUMERIC.
        parsed = value if isinstance(value, Decimal) else Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"record_llm_usage payload {field_name!r} must be a finite non-negative number") from exc
    if not parsed.is_finite() or parsed < 0:
        raise ValueError(f"record_llm_usage payload {field_name!r} must be a finite non-negative number")
    return parsed


def _json_object(value: Any, field_name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if type(value) is not dict:
        raise ValueError(f"record_llm_usage payload {field_name!r} must be a dict, got {type(value).__name__}")
    copied = deepcopy(value)
    try:
        json.dumps(copied, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"record_llm_usage payload {field_name!r} must be a finite JSON object") from exc
    return copied


def _decode_created_at(value: Any) -> datetime | None:
    if value is None:
        return None
    raw_value = _require_unpadded_string(value, "created_at")
    try:
        created_at = datetime.fromisoformat(raw_value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("record_llm_usage payload 'created_at' must be an ISO timestamp") from exc
    return created_at


def _decode_price_snapshot(payload: Mapping[str, Any]) -> AttemptPriceSnapshot | None:
    raw_snapshot = payload.get("price_snapshot")
    raw_digest = payload.get("price_snapshot_digest")
    if raw_snapshot is None:
        if raw_digest is not None:
            raise ValueError("record_llm_usage payload cannot contain price_snapshot_digest without price_snapshot")
        return None
    if type(raw_snapshot) is not dict:
        raise ValueError("record_llm_usage payload 'price_snapshot' must be an object")
    snapshot = AttemptPriceSnapshot.from_payload(raw_snapshot)
    if raw_digest != snapshot.digest:
        raise ValueError("record_llm_usage payload price_snapshot_digest does not match price_snapshot")
    return snapshot


def _charge_decimal(value: Any, field_name: str) -> Decimal:
    if type(value) is not str or not value or value != value.strip():
        raise ValueError(f"record_llm_usage payload charge line {field_name!r} must be an exact decimal string")
    try:
        parsed = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(
            f"record_llm_usage payload charge line {field_name!r} must be an exact decimal string"
        ) from exc
    if not parsed.is_finite() or parsed < 0:
        raise ValueError(f"record_llm_usage payload charge line {field_name!r} must be finite and non-negative")
    return parsed


def _decode_execution_charge(payload: Mapping[str, Any], *, total: Decimal) -> ExecutionCharge | None:
    present_fields = set(payload).intersection(_CHARGE_PAYLOAD_FIELDS)
    if not present_fields:
        return None
    required_fields = set(_CHARGE_PAYLOAD_FIELDS) - {"charge_source_reference"}
    if not required_fields.issubset(payload) or any(payload[field] is None for field in required_fields):
        raise ValueError("record_llm_usage payload must contain a complete execution charge envelope")

    raw_lines = payload["billable_line_items"]
    if type(raw_lines) is not list or not raw_lines:
        raise ValueError("record_llm_usage payload 'billable_line_items' must be a non-empty list")
    line_keys = {
        "meter",
        "quantity",
        "unit",
        "unit_size",
        "unit_price",
        "amount",
        "rate_entry_id",
        "dimensions",
    }
    lines: list[BillableLineItem] = []
    for index, raw_line in enumerate(raw_lines):
        if type(raw_line) is not dict:
            raise ValueError(f"record_llm_usage payload billable_line_items[{index}] must be an object")
        unknown = sorted(set(raw_line) - line_keys)
        missing = sorted(line_keys - set(raw_line))
        if unknown or missing:
            raise ValueError(
                f"record_llm_usage payload billable_line_items[{index}] has missing={missing}, unknown={unknown}"
            )
        try:
            lines.append(
                BillableLineItem(
                    meter=raw_line["meter"],
                    quantity=_charge_decimal(raw_line["quantity"], "quantity"),
                    unit=raw_line["unit"],
                    unit_size=_charge_decimal(raw_line["unit_size"], "unit_size"),
                    unit_price=_charge_decimal(raw_line["unit_price"], "unit_price"),
                    amount=_charge_decimal(raw_line["amount"], "amount"),
                    rate_entry_id=raw_line["rate_entry_id"],
                    dimensions=raw_line["dimensions"],
                )
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(f"record_llm_usage payload billable_line_items[{index}] is invalid: {exc}") from exc

    try:
        charge = ExecutionCharge(
            source=payload["charge_source"],
            lines=tuple(lines),
            total=total,
            source_reference=payload.get("charge_source_reference"),
            currency=payload["charge_currency"],
        )
    except (TypeError, ValueError) as exc:
        raise ValueError(f"record_llm_usage payload execution charge is invalid: {exc}") from exc
    digest = payload["charge_digest"]
    if type(digest) is not str or digest != charge.digest:
        raise ValueError("record_llm_usage payload 'charge_digest' does not match the execution charge")
    return charge


class UnsupportedUsageContract(ValueError):
    """A retained outbox receipt uses a contract the current writer cannot process."""


@dataclass(frozen=True, slots=True)
class LlmUsageOutboxPayload:
    """One authoritative representation of the durable ``record_llm_usage`` event.

    ``principal_type`` defaults only while decoding queued rows created before
    migration 0124; that migration documents the missing value as system work.
    Token/cost and JSON-object defaults retain the handler's durable legacy
    semantics for already-queued rows.
    """

    usage_event_key: str
    created_at: datetime | None
    tenant_name: str
    user_id: str | None
    principal_type: UsagePrincipalType
    agent_id: str | None
    agent_name: str | None
    conversation_id: str | None
    call_id: str | None
    provider: str
    model_name: str
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    cache_write_tokens: int
    reasoning_tokens: int
    input_cost_usd: Decimal
    output_cost_usd: Decimal
    cached_cost_usd: Decimal
    cache_write_cost_usd: Decimal
    total_cost_usd: Decimal
    pricing_version: str
    pricing_basis: dict[str, Any]
    duration_ms: int | None
    success: bool
    error_type: str | None
    metadata: dict[str, Any]
    budget_provider: str | None = None
    budget_subject_type: str | None = None
    budget_subject_id: str | None = None
    budget_subject_key: str | None = None
    attribution_provider: str | None = None
    attribution_subject_type: str | None = None
    attribution_subject_id: str | None = None
    attribution_subject_key: str | None = None
    budget_period_start: str | None = None
    budget_policy_id: str | None = None
    budget_policy_version: int | None = None
    budget_policy_digest: str | None = None
    budget_operation_id: str | None = None
    budget_reporting_lineage: list[dict[str, Any]] | None = None
    budget_context_snapshot: dict[str, Any] | None = None
    requested_model_name: str | None = None
    resolved_model_name: str | None = None
    served_model_name: str | None = None
    operation_name: str | None = None
    service_tier: str | None = None
    execution_charge: ExecutionCharge | None = None
    installation_id: str | None = None
    billing_scope_id: str | None = None
    credential_version_id: str | None = None
    rate_card_id: str | None = None
    price_snapshot: AttemptPriceSnapshot | None = None
    accounting_contract_version: int = CURRENT_ACCOUNTING_CONTRACT_VERSION
    usage_event_digest: str = field(init=False)

    def __post_init__(self) -> None:
        self._normalize_identity_and_amounts()
        self._validate_contract_and_charge_shape()
        self._normalize_budget_strings()
        self._validate_charge_identity()
        self._validate_charge_costs()
        self._validate_budget_fields()
        canonical_event = {"schema": "agentflow.llm_usage_event.v2", "event": self._payload_without_event_digest()}
        object.__setattr__(self, "usage_event_digest", canonical_json_digest(canonical_event))

    def _normalize_identity_and_amounts(self) -> None:
        object.__setattr__(self, "usage_event_key", _require_unpadded_string(self.usage_event_key, "usage_event_key"))
        object.__setattr__(self, "tenant_name", _require_unpadded_string(self.tenant_name, "tenant_name"))
        object.__setattr__(self, "user_id", _optional_unpadded_string(self.user_id, "user_id"))
        if type(self.principal_type) is not str or self.principal_type not in _USAGE_PRINCIPAL_TYPES:
            raise ValueError("record_llm_usage payload 'principal_type' must be human, service, or system")
        for field_name in ("agent_id", "agent_name", "conversation_id", "call_id", "error_type"):
            object.__setattr__(
                self,
                field_name,
                _optional_unpadded_string(getattr(self, field_name), field_name),
            )
        for field_name in ("provider", "model_name", "pricing_version"):
            object.__setattr__(self, field_name, _require_unpadded_string(getattr(self, field_name), field_name))
        for field_name in (
            "input_tokens",
            "output_tokens",
            "cached_tokens",
            "cache_write_tokens",
            "reasoning_tokens",
        ):
            object.__setattr__(self, field_name, _non_negative_int(getattr(self, field_name), field_name, default=0))
        for field_name in (
            "input_cost_usd",
            "output_cost_usd",
            "cached_cost_usd",
            "cache_write_cost_usd",
            "total_cost_usd",
        ):
            object.__setattr__(self, field_name, _non_negative_cost(getattr(self, field_name), field_name))
        object.__setattr__(self, "pricing_basis", _json_object(self.pricing_basis, "pricing_basis"))
        object.__setattr__(self, "metadata", _json_object(self.metadata, "metadata"))
        object.__setattr__(self, "duration_ms", _non_negative_int(self.duration_ms, "duration_ms"))
        if type(self.success) is not bool:
            raise ValueError("record_llm_usage payload 'success' must be a bool")

    def _validate_contract_and_charge_shape(self) -> None:
        if (
            type(self.accounting_contract_version) is not int
            or self.accounting_contract_version != CURRENT_ACCOUNTING_CONTRACT_VERSION
        ):
            raise UnsupportedUsageContract("record_llm_usage requires accounting_contract_version=1")
        if self.execution_charge is not None:
            if not isinstance(self.execution_charge, ExecutionCharge):
                raise TypeError("record_llm_usage payload 'execution_charge' must be an ExecutionCharge")
            if self.execution_charge.total != self.total_cost_usd:
                raise ValueError("record_llm_usage payload execution charge total must equal total_cost_usd")
            if self.execution_charge.source_reference is None:
                raise ValueError("record_llm_usage payload execution charge requires charge_source_reference")
        if self.price_snapshot is not None and not isinstance(self.price_snapshot, AttemptPriceSnapshot):
            raise TypeError("record_llm_usage payload 'price_snapshot' must be an AttemptPriceSnapshot")
        if self.created_at is not None:
            if not isinstance(self.created_at, datetime) or self.created_at.tzinfo is None:
                raise ValueError("record_llm_usage payload 'created_at' must be timezone-aware")
            object.__setattr__(self, "created_at", self.created_at.astimezone(timezone.utc))

    def _normalize_budget_strings(self) -> None:
        for field_name in (
            "budget_provider",
            "budget_subject_type",
            "budget_subject_id",
            "budget_subject_key",
            "attribution_provider",
            "attribution_subject_type",
            "attribution_subject_id",
            "attribution_subject_key",
            "budget_policy_id",
            "budget_policy_digest",
            "budget_operation_id",
            "requested_model_name",
            "resolved_model_name",
            "served_model_name",
            "operation_name",
            "service_tier",
            *_CHARGE_IDENTITY_FIELDS,
        ):
            object.__setattr__(self, field_name, _optional_unpadded_string(getattr(self, field_name), field_name))

    def _validate_charge_identity(self) -> None:
        if self.price_snapshot is not None:
            if self.price_snapshot.provider != self.provider:
                raise ValueError("record_llm_usage price snapshot provider must match the usage event")
            if self.price_snapshot.model_name != self.model_name:
                raise ValueError("record_llm_usage price snapshot model_name must match the usage event")
        charge_identity = {field_name: getattr(self, field_name) for field_name in _CHARGE_IDENTITY_FIELDS}
        if self.execution_charge is None:
            if any(value is not None for value in charge_identity.values()):
                raise ValueError("record_llm_usage payload cannot contain billing identity without an execution charge")
        else:
            for field_name in ("billing_scope_id", "credential_version_id"):
                if charge_identity[field_name] is None:
                    raise ValueError(f"record_llm_usage payload execution charge requires {field_name}")
            if self._has_rate_card_allocation:
                if self.price_snapshot is None and self.rate_card_id is None:
                    raise ValueError(
                        "record_llm_usage payload rate_card_id must equal the execution charge source_reference "
                        "unless an immutable price snapshot is present"
                    )
                if self.rate_card_id is not None and self.rate_card_id != self.execution_charge.source_reference:
                    raise ValueError(
                        "record_llm_usage payload rate_card_id must equal the execution charge source_reference"
                    )
                if self.price_snapshot is not None and any(
                    not self.price_snapshot.contains_charge_line(line)
                    and not (
                        self.execution_charge.source == "estimated_ceiling"
                        and not self.price_snapshot.contains_meter(line.meter)
                        and self.price_snapshot.contains_conservative_cache_ceiling_line(line)
                    )
                    for line in self.execution_charge.lines
                ):
                    raise ValueError("record_llm_usage execution charge contains a rate absent from its price snapshot")
                if (
                    self.price_snapshot is not None
                    and self.price_snapshot.source_reference != self.execution_charge.source_reference
                ):
                    raise ValueError("record_llm_usage execution charge source does not match its price snapshot")
            elif self.rate_card_id is not None:
                raise ValueError("record_llm_usage payload rate_card_id must be absent for a request-total charge")

    def _validate_charge_costs(self) -> None:
        if self.execution_charge is None:
            if self.success:
                raise ValueError("record_llm_usage current successful payload requires an execution charge")
            if any(
                cost != 0
                for cost in (
                    self.input_cost_usd,
                    self.output_cost_usd,
                    self.cached_cost_usd,
                    self.cache_write_cost_usd,
                    self.total_cost_usd,
                )
            ):
                raise ValueError("record_llm_usage current payload cannot record spend without an execution charge")
        elif self._has_rate_card_allocation:
            if (
                self.input_cost_usd + self.output_cost_usd + self.cached_cost_usd + self.cache_write_cost_usd
                != self.total_cost_usd
            ):
                raise ValueError("record_llm_usage rate-card component costs must sum to total_cost_usd")
        elif any(
            cost != 0
            for cost in (
                self.input_cost_usd,
                self.output_cost_usd,
                self.cached_cost_usd,
                self.cache_write_cost_usd,
            )
        ):
            raise ValueError("record_llm_usage request-total charge cannot invent allocated component costs")
        if (
            self.price_snapshot is not None
            and self.execution_charge is not None
            and self.execution_charge.source == "estimated_ceiling"
            and not self._has_rate_card_allocation
        ):
            if self.total_cost_usd != self.price_snapshot.ceiling_usd:
                raise ValueError("record_llm_usage request-total charge must equal its price snapshot ceiling")
            expected_reference = f"attempt_price_snapshot:{self.price_snapshot.digest}"
            if self.execution_charge.source_reference != expected_reference:
                raise ValueError("record_llm_usage request-total charge must reference its price snapshot digest")

    def _validate_budget_fields(self) -> None:
        if self.budget_period_start is not None:
            date.fromisoformat(_require_unpadded_string(self.budget_period_start, "budget_period_start"))
        if self.budget_operation_id is not None:
            uuid.UUID(self.budget_operation_id)
            if self.budget_period_start is None:
                raise ValueError("budget_operation_id requires budget_period_start")
        if self.budget_policy_version is not None and (
            type(self.budget_policy_version) is not int or self.budget_policy_version <= 0
        ):
            raise ValueError("record_llm_usage payload 'budget_policy_version' must be a positive int")
        for field_name in (
            "budget_subject_key",
            "attribution_subject_key",
            "budget_policy_digest",
        ):
            value = getattr(self, field_name)
            if value is not None and len(value) != 64:
                raise ValueError(f"record_llm_usage payload {field_name!r} must be a 64-character digest")
        if self.budget_reporting_lineage is not None:
            if type(self.budget_reporting_lineage) is not list:
                raise ValueError("record_llm_usage payload 'budget_reporting_lineage' must be a list")
            json.dumps(self.budget_reporting_lineage, allow_nan=False)
        if self.budget_context_snapshot is not None:
            object.__setattr__(
                self,
                "budget_context_snapshot",
                _json_object(self.budget_context_snapshot, "budget_context_snapshot"),
            )

    @property
    def _has_rate_card_allocation(self) -> bool:
        """True when the charge allocates spend across rate-card meters.

        Exact ``rate_card`` charges always do. An ``estimated_ceiling`` does
        only when it was priced from the captured card; a request-level
        ceiling carries no allocation and therefore no ``rate_card_id``.
        """
        if self.execution_charge is None:
            return False
        return self.execution_charge.source == "rate_card" or (
            self.execution_charge.source == "estimated_ceiling" and self.rate_card_id is not None
        )

    @classmethod
    def decode(cls, payload: Mapping[str, Any]) -> LlmUsageOutboxPayload:
        """Strictly decode a durable JSON payload, retaining documented queued-row defaults."""
        if not isinstance(payload, Mapping):
            raise TypeError(f"record_llm_usage payload must be a mapping, got {type(payload).__name__}")
        if (
            type(payload.get("accounting_contract_version")) is not int
            or payload["accounting_contract_version"] != CURRENT_ACCOUNTING_CONTRACT_VERSION
        ):
            raise UnsupportedUsageContract("record_llm_usage requires accounting_contract_version=1")
        unknown_fields = sorted(set(payload) - _PAYLOAD_KEYS)
        if unknown_fields:
            raise ValueError(f"record_llm_usage payload has unknown fields: {unknown_fields}")
        if "success" not in payload:
            raise KeyError("record_llm_usage payload requires bool 'success' field; got NoneType")
        missing_fields = sorted(_REQUIRED_PAYLOAD_FIELDS - set(payload))
        if missing_fields:
            raise KeyError(f"record_llm_usage payload missing required fields: {missing_fields}")

        principal_type = payload.get("principal_type", "system")
        total_cost = _non_negative_cost(payload.get("total_cost_usd", 0), "total_cost_usd")
        usage_event = cls(
            usage_event_key=payload["usage_event_key"],
            created_at=_decode_created_at(payload.get("created_at")),
            tenant_name=payload["tenant_name"],
            user_id=payload.get("user_id"),
            principal_type=principal_type,
            agent_id=payload.get("agent_id"),
            agent_name=payload.get("agent_name"),
            conversation_id=payload.get("conversation_id"),
            call_id=payload.get("call_id"),
            provider=payload["provider"],
            model_name=payload["model_name"],
            input_tokens=payload.get("input_tokens", 0),
            output_tokens=payload.get("output_tokens", 0),
            cached_tokens=payload.get("cached_tokens", 0),
            cache_write_tokens=payload.get("cache_write_tokens", 0),
            reasoning_tokens=payload.get("reasoning_tokens", 0),
            input_cost_usd=payload.get("input_cost_usd", 0),
            output_cost_usd=payload.get("output_cost_usd", 0),
            cached_cost_usd=payload.get("cached_cost_usd", 0),
            cache_write_cost_usd=payload.get("cache_write_cost_usd", 0),
            total_cost_usd=total_cost,
            pricing_version=payload["pricing_version"],
            pricing_basis=cast(dict[str, Any], payload.get("pricing_basis")),
            duration_ms=payload.get("duration_ms"),
            success=payload["success"],
            error_type=payload.get("error_type"),
            metadata=cast(dict[str, Any], payload.get("metadata")),
            execution_charge=_decode_execution_charge(payload, total=total_cost),
            accounting_contract_version=payload["accounting_contract_version"],
            **{field_name: payload.get(field_name) for field_name in _CHARGE_IDENTITY_FIELDS},
            **{field_name: payload.get(field_name) for field_name in _BUDGET_PAYLOAD_FIELDS},
            price_snapshot=_decode_price_snapshot(payload),
        )
        supplied_digest = payload.get("usage_event_digest")
        if supplied_digest is not None and supplied_digest != usage_event.usage_event_digest:
            raise ValueError("record_llm_usage payload 'usage_event_digest' does not match the immutable event")
        return usage_event

    def _payload_without_event_digest(self) -> dict[str, Any]:
        """Return normalized durable event facts used by payloads and idempotency."""

        def json_cost(value: Decimal) -> str:
            return str(value)

        payload = {
            "usage_event_key": self.usage_event_key,
            "created_at": self.created_at.isoformat() if self.created_at is not None else None,
            "tenant_name": self.tenant_name,
            "user_id": self.user_id,
            "principal_type": self.principal_type,
            "agent_id": self.agent_id,
            "agent_name": self.agent_name,
            "conversation_id": self.conversation_id,
            "call_id": self.call_id,
            "provider": self.provider,
            "model_name": self.model_name,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_tokens": self.cached_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "input_cost_usd": json_cost(self.input_cost_usd),
            "output_cost_usd": json_cost(self.output_cost_usd),
            "cached_cost_usd": json_cost(self.cached_cost_usd),
            "cache_write_cost_usd": json_cost(self.cache_write_cost_usd),
            "total_cost_usd": json_cost(self.total_cost_usd),
            "pricing_version": self.pricing_version,
            "pricing_basis": deepcopy(self.pricing_basis),
            "duration_ms": self.duration_ms,
            "success": self.success,
            "error_type": self.error_type,
            "metadata": deepcopy(self.metadata),
            "accounting_contract_version": self.accounting_contract_version,
        }
        for field_name in _BUDGET_PAYLOAD_FIELDS:
            value = getattr(self, field_name)
            if value is not None:
                payload[field_name] = deepcopy(value)
        if self.execution_charge is not None:
            charge_payload = self.execution_charge.to_payload()
            payload.update(
                {
                    "billable_line_items": charge_payload["lines"],
                    "charge_source": charge_payload["source"],
                    "charge_currency": charge_payload["currency"],
                    "charge_digest": charge_payload["digest"],
                    "charge_source_reference": charge_payload["source_reference"],
                }
            )
        for field_name in _CHARGE_IDENTITY_FIELDS:
            value = getattr(self, field_name)
            if value is not None:
                payload[field_name] = value
        if self.price_snapshot is not None:
            payload["price_snapshot"] = self.price_snapshot.to_payload()
            payload["price_snapshot_digest"] = self.price_snapshot.digest
        return payload

    def to_payload(self) -> dict[str, Any]:
        """Return the stable durable JSON shape emitted by current producers."""
        return {**self._payload_without_event_digest(), "usage_event_digest": self.usage_event_digest}

    def indexed_column_projection(self) -> dict[str, Any]:
        """Project handler-specific typed columns stored beside the JSONB payload."""
        if self.created_at is None:
            raise ValueError("record_llm_usage payload 'created_at' is required for outbox indexing")
        return {
            "usage_event_key": self.usage_event_key,
            "usage_tenant_name": self.tenant_name,
            "usage_user_id": self.user_id,
            "usage_principal_type": self.principal_type,
            "usage_created_at": self.created_at,
            "usage_total_cost_usd": self.total_cost_usd,
            "usage_budget_period_start": (
                date.fromisoformat(self.budget_period_start) if self.budget_period_start is not None else None
            ),
            "usage_budget_subject_key": self.budget_subject_key,
            "usage_attribution_subject_key": self.attribution_subject_key,
            "usage_budget_operation_id": (
                uuid.UUID(self.budget_operation_id) if self.budget_operation_id is not None else None
            ),
            "usage_budget_event_key": self.usage_event_key if self.budget_operation_id is not None else None,
        }

    def sql_bind_projection(self) -> dict[str, Any]:
        """Project values for ``llm_usage_events`` binds without owning SQL or transactions."""
        params: dict[str, Any] = {
            "usage_event_key": self.usage_event_key,
            "usage_event_digest": self.usage_event_digest,
            "accounting_contract_version": self.accounting_contract_version,
        }
        if self.created_at is not None:
            params["created_at"] = self.created_at
        params.update(
            {
                "tenant_name": self.tenant_name,
                "principal_type": self.principal_type,
                "provider": self.provider,
                "model_name": self.model_name,
                "pricing_version": self.pricing_version,
                "success": self.success,
                "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens,
                "cached_tokens": self.cached_tokens,
                "cache_write_tokens": self.cache_write_tokens,
                "reasoning_tokens": self.reasoning_tokens,
                "input_cost_usd": self.input_cost_usd,
                "output_cost_usd": self.output_cost_usd,
                "cached_cost_usd": self.cached_cost_usd,
                "cache_write_cost_usd": self.cache_write_cost_usd,
                "total_cost_usd": self.total_cost_usd,
                "user_id": self.user_id,
                "agent_id": self.agent_id,
                "agent_name": self.agent_name,
                "conversation_id": self.conversation_id,
                "call_id": self.call_id,
                "duration_ms": self.duration_ms,
                "error_type": self.error_type,
                "metadata": json.dumps(self.metadata),
                "pricing_basis": json.dumps(self.pricing_basis),
            }
        )
        if self.execution_charge is not None:
            charge_payload = self.execution_charge.to_payload()
            params.update(
                {
                    "billable_line_items": json.dumps(charge_payload["lines"]),
                    "charge_source": charge_payload["source"],
                    "charge_currency": charge_payload["currency"],
                    "charge_digest": charge_payload["digest"],
                    "charge_source_reference": charge_payload["source_reference"],
                }
            )
        if self.price_snapshot is not None:
            params["price_snapshot"] = json.dumps(self.price_snapshot.to_payload())
            params["price_snapshot_digest"] = self.price_snapshot.digest
        for field_name in _CHARGE_IDENTITY_FIELDS:
            value = getattr(self, field_name)
            if value is not None:
                params[field_name] = value
        for field_name in (
            "budget_provider",
            "budget_subject_type",
            "budget_subject_id",
            "budget_subject_key",
            "attribution_provider",
            "attribution_subject_type",
            "attribution_subject_id",
            "attribution_subject_key",
            "budget_policy_id",
            "budget_policy_version",
            "requested_model_name",
            "resolved_model_name",
            "served_model_name",
            "operation_name",
            "service_tier",
        ):
            value = getattr(self, field_name)
            if value is not None:
                params[field_name] = value
        if self.budget_operation_id is not None:
            params["budget_operation_id"] = uuid.UUID(self.budget_operation_id)
        if self.budget_period_start is not None:
            params["budget_period_start"] = date.fromisoformat(self.budget_period_start)
        if self.budget_reporting_lineage is not None:
            params["budget_reporting_lineage"] = json.dumps(self.budget_reporting_lineage)
        if self.budget_context_snapshot is not None:
            params["budget_context_snapshot"] = json.dumps(self.budget_context_snapshot)
        return params


__all__ = [
    "CURRENT_ACCOUNTING_CONTRACT_VERSION",
    "UnsupportedUsageContract",
    "LlmUsageOutboxPayload",
    "UsagePrincipalType",
]
