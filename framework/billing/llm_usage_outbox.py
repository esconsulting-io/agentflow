"""Strict durable payload contract for per-call LLM usage accounting."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, timezone
import json
import math
from typing import Any, Literal, Mapping, cast
import uuid

UsagePrincipalType = Literal["human", "service", "system"]

_USAGE_PRINCIPAL_TYPES = frozenset({"human", "service", "system"})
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
    if type(value) is not str or not value or value != value.strip():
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


def _non_negative_cost(value: Any, field_name: str) -> float:
    if value is None:
        return 0.0
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError(f"record_llm_usage payload {field_name!r} must be a finite non-negative number")
    return float(value)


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
    input_cost_usd: float
    output_cost_usd: float
    cached_cost_usd: float
    cache_write_cost_usd: float
    total_cost_usd: float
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

    def __post_init__(self) -> None:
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
        if self.created_at is not None:
            if not isinstance(self.created_at, datetime) or self.created_at.tzinfo is None:
                raise ValueError("record_llm_usage payload 'created_at' must be timezone-aware")
            object.__setattr__(self, "created_at", self.created_at.astimezone(timezone.utc))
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
        ):
            object.__setattr__(self, field_name, _optional_unpadded_string(getattr(self, field_name), field_name))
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

    @classmethod
    def decode(cls, payload: Mapping[str, Any]) -> LlmUsageOutboxPayload:
        """Strictly decode a durable JSON payload, retaining documented queued-row defaults."""
        if not isinstance(payload, Mapping):
            raise TypeError(f"record_llm_usage payload must be a mapping, got {type(payload).__name__}")
        unknown_fields = sorted(set(payload) - _PAYLOAD_KEYS)
        if unknown_fields:
            raise ValueError(f"record_llm_usage payload has unknown fields: {unknown_fields}")
        if "success" not in payload:
            raise KeyError("record_llm_usage payload requires bool 'success' field; got NoneType")
        missing_fields = sorted(_REQUIRED_PAYLOAD_FIELDS - set(payload))
        if missing_fields:
            raise KeyError(f"record_llm_usage payload missing required fields: {missing_fields}")

        principal_type = payload.get("principal_type", "system")
        return cls(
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
            input_cost_usd=payload.get("input_cost_usd", 0.0),
            output_cost_usd=payload.get("output_cost_usd", 0.0),
            cached_cost_usd=payload.get("cached_cost_usd", 0.0),
            cache_write_cost_usd=payload.get("cache_write_cost_usd", 0.0),
            total_cost_usd=payload.get("total_cost_usd", 0.0),
            pricing_version=payload["pricing_version"],
            pricing_basis=cast(dict[str, Any], payload.get("pricing_basis")),
            duration_ms=payload.get("duration_ms"),
            success=payload["success"],
            error_type=payload.get("error_type"),
            metadata=cast(dict[str, Any], payload.get("metadata")),
            **{field_name: payload.get(field_name) for field_name in _BUDGET_PAYLOAD_FIELDS},
        )

    def to_payload(self) -> dict[str, Any]:
        """Return the stable durable JSON shape emitted by current producers."""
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
            "input_cost_usd": self.input_cost_usd,
            "output_cost_usd": self.output_cost_usd,
            "cached_cost_usd": self.cached_cost_usd,
            "cache_write_cost_usd": self.cache_write_cost_usd,
            "total_cost_usd": self.total_cost_usd,
            "pricing_version": self.pricing_version,
            "pricing_basis": deepcopy(self.pricing_basis),
            "duration_ms": self.duration_ms,
            "success": self.success,
            "error_type": self.error_type,
            "metadata": deepcopy(self.metadata),
        }
        for field_name in _BUDGET_PAYLOAD_FIELDS:
            value = getattr(self, field_name)
            if value is not None:
                payload[field_name] = deepcopy(value)
        return payload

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
        params: dict[str, Any] = {"usage_event_key": self.usage_event_key}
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


__all__ = ["LlmUsageOutboxPayload", "UsagePrincipalType"]
