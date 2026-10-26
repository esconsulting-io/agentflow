#!/usr/bin/env python3
"""Build a deterministic provider-pricing verification report from captured JSON.

This script deliberately has no network or AgentFlow runtime imports. Captures
must come from a separately reviewed direct-provider command and must identify
the route used so replay cannot bless a direct-provider model sent through a
router.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit

CAPTURE_SCHEMA = "provider-pricing-capture/v1"
RATE_CARD_SCHEMA = "provider-pricing-rate-card/v1"
REPORT_SCHEMA = "provider-pricing-verification/v2"
DEFAULT_TOLERANCE_USD = Decimal("0.000000000001")

_PROVIDERS = frozenset({"anthropic", "bedrock", "google", "openai", "openrouter", "xai"})
_MODEL_PREFIXES = {
    "anthropic": frozenset({"anthropic"}),
    "bedrock": frozenset({"bedrock"}),
    "google": frozenset({"gemini", "google"}),
    "openai": frozenset({"openai"}),
    "openrouter": frozenset({"openrouter"}),
    "xai": frozenset({"xai"}),
}
_CORRELATION_HEADERS = {
    "cf-ray": "cf_ray",
    "openai-request-id": "openai_request_id",
    "request-id": "request_id",
    "x-amzn-requestid": "x_amzn_request_id",
    "x-generation-id": "x_generation_id",
    "x-goog-request-id": "x_goog_request_id",
    "x-request-id": "x_request_id",
}
_CORRELATION_FIELDS = {
    "id": "response_id",
    "request_id": "request_id",
    "response_id": "response_id",
}
_RATE_KEYS = ("input", "output", "cached", "cache_write")
_DECIMAL_TEXT = re.compile(r"^[+]?((\d+(\.\d*)?)|(\.\d+))([eE][+-]?\d+)?$")
_OPENROUTER_EVIDENCE_IMPORTER = "openrouter_generation/v1"


class VerificationInputError(ValueError):
    """A capture or rate source violates the replay contract."""


@dataclass(frozen=True, slots=True)
class Usage:
    input_tokens: int
    output_tokens: int
    cached_input_tokens: int
    cache_write_input_tokens: int
    reasoning_output_tokens: int = 0

    def as_report(self) -> dict[str, int]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "cache_write_input_tokens": self.cache_write_input_tokens,
            "reasoning_output_tokens": self.reasoning_output_tokens,
        }

    @property
    def billable_input_tokens(self) -> int:
        return self.input_tokens + self.cached_input_tokens + self.cache_write_input_tokens


@dataclass(frozen=True, slots=True)
class SelectedRates:
    rates: dict[str, Decimal]
    source: dict[str, Any]
    rate_tier: str
    service_tier: str


@dataclass(frozen=True, slots=True)
class BillingEvidence:
    provider: str
    total_usd: Decimal
    importer: str
    provider_record_ids: dict[str, str]
    raw_source_sha256: str

    def as_report(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "importer": self.importer,
            "provider_record_ids": self.provider_record_ids,
            "raw_source_sha256": self.raw_source_sha256,
            "total_usd": str(self.total_usd),
        }


def _mapping(value: Any, field_name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or any(type(key) is not str for key in value):
        raise VerificationInputError(f"{field_name} must be an object with string keys")
    return value


def _string(value: Any, field_name: str) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise VerificationInputError(f"{field_name} must be a non-empty, unpadded string")
    return value


def _exact_keys(mapping: Mapping[str, Any], expected: set[str], field_name: str) -> None:
    actual = set(mapping)
    missing = sorted(expected - actual)
    unexpected = sorted(actual - expected)
    if missing:
        raise VerificationInputError(f"{field_name} is missing required fields: {', '.join(missing)}")
    if unexpected:
        raise VerificationInputError(f"{field_name} has unexpected fields: {', '.join(unexpected)}")


def _utc_timestamp(value: Any, field_name: str) -> str:
    text = _string(value, field_name)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise VerificationInputError(f"{field_name} must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timezone.utc.utcoffset(parsed):
        raise VerificationInputError(f"{field_name} must identify an exact UTC instant")
    return text


def _non_negative_int(value: Any, field_name: str) -> int:
    if type(value) is not int or value < 0:
        raise VerificationInputError(f"{field_name} must be a non-negative integer")
    return value


def _decimal(value: Any, field_name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise VerificationInputError(f"{field_name} must be a finite non-negative decimal")
    if isinstance(value, Decimal):
        parsed = value
    elif type(value) is int:
        parsed = Decimal(value)
    elif type(value) is float:
        raise VerificationInputError(
            f"{field_name} must not be a binary float; use a Decimal, integer, or decimal string"
        )
    elif type(value) is str and _DECIMAL_TEXT.fullmatch(value):
        try:
            parsed = Decimal(value)
        except InvalidOperation as exc:
            raise VerificationInputError(f"{field_name} must be a finite non-negative decimal") from exc
    else:
        raise VerificationInputError(f"{field_name} must be a finite non-negative decimal")
    if not parsed.is_finite() or parsed < 0:
        raise VerificationInputError(f"{field_name} must be a finite non-negative decimal")
    return parsed


def _provider_json_decimal(value: Any, field_name: str) -> Decimal:
    if type(value) not in {int, Decimal}:
        raise VerificationInputError(f"{field_name} must be a JSON number in the provider response")
    return _decimal(value, field_name)


def _optional_int(mapping: Mapping[str, Any], key: str, field_name: str) -> int:
    if key not in mapping or mapping[key] is None:
        return 0
    return _non_negative_int(mapping[key], field_name)


def _optional_consistent_int(mapping: Mapping[str, Any], keys: Sequence[str], field_name: str) -> int | None:
    present = [(key, mapping[key]) for key in keys if key in mapping and mapping[key] is not None]
    if not present:
        return None
    values = {_non_negative_int(value, f"{field_name}.{key}") for key, value in present}
    if len(values) != 1:
        raise VerificationInputError(f"{field_name} has conflicting provider fields")
    return values.pop()


def _one_required_int(mapping: Mapping[str, Any], keys: Sequence[str], field_name: str) -> int:
    present = [(key, mapping[key]) for key in keys if key in mapping and mapping[key] is not None]
    if not present:
        raise VerificationInputError(f"{field_name} is required")
    values = {_non_negative_int(value, f"{field_name}.{key}") for key, value in present}
    if len(values) != 1:
        raise VerificationInputError(f"{field_name} has conflicting provider fields")
    return values.pop()


def _optional_details(usage: Mapping[str, Any], *keys: str) -> Mapping[str, Any]:
    present = [(key, usage[key]) for key in keys if key in usage and usage[key] is not None]
    if not present:
        return {}
    details = [_mapping(value, f"usage.{key}") for key, value in present]
    if len(details) > 1 and any(item != details[0] for item in details[1:]):
        raise VerificationInputError("usage has conflicting token-detail objects")
    return details[0]


def _common_openai_usage(response: Mapping[str, Any]) -> Usage:
    usage = _mapping(response.get("usage"), "response.usage")
    input_total = _one_required_int(usage, ("prompt_tokens", "input_tokens"), "usage.input_tokens")
    output_tokens = _one_required_int(usage, ("completion_tokens", "output_tokens"), "usage.output_tokens")
    details = _optional_details(usage, "prompt_tokens_details", "input_tokens_details")
    cached = _optional_consistent_int(usage, ("cache_read_input_tokens",), "usage.cache_read_input_tokens")
    detailed_cached = _optional_consistent_int(details, ("cached_tokens",), "usage.details.cached_tokens")
    if cached is not None and detailed_cached is not None and cached != detailed_cached:
        raise VerificationInputError("usage has conflicting cached token fields")
    cached = cached if cached is not None else detailed_cached or 0
    cache_write = _optional_consistent_int(
        usage,
        ("cache_creation_input_tokens", "cache_write_input_tokens"),
        "usage.cache_write_input_tokens",
    )
    detailed_write = _optional_consistent_int(
        details,
        ("cache_creation_tokens", "cache_write_tokens"),
        "usage.details.cache_write_tokens",
    )
    if cache_write is not None and detailed_write is not None and cache_write != detailed_write:
        raise VerificationInputError("usage has conflicting cache-write token fields")
    cache_write = cache_write if cache_write is not None else detailed_write or 0
    if cached + cache_write > input_total:
        raise VerificationInputError("cached and cache-write tokens must not exceed total input tokens")
    output_details = _optional_details(usage, "completion_tokens_details", "output_tokens_details")
    reasoning = _optional_int(output_details, "reasoning_tokens", "usage.output_details.reasoning_tokens")
    if reasoning > output_tokens:
        raise VerificationInputError("reasoning tokens must not exceed output tokens")
    total_tokens = usage.get("total_tokens")
    if (
        total_tokens is not None
        and _non_negative_int(total_tokens, "usage.total_tokens") != input_total + output_tokens
    ):
        raise VerificationInputError("usage.total_tokens conflicts with input and output token counts")
    return Usage(input_total - cached - cache_write, output_tokens, cached, cache_write, reasoning)


def _extract_usage(provider: str, response: Mapping[str, Any]) -> Usage:
    if provider in {"openai", "openrouter", "xai"}:
        return _common_openai_usage(response)
    if provider == "anthropic":
        usage = _mapping(response.get("usage"), "response.usage")
        return Usage(
            _non_negative_int(usage.get("input_tokens"), "usage.input_tokens"),
            _non_negative_int(usage.get("output_tokens"), "usage.output_tokens"),
            _optional_int(usage, "cache_read_input_tokens", "usage.cache_read_input_tokens"),
            _optional_int(usage, "cache_creation_input_tokens", "usage.cache_creation_input_tokens"),
        )
    if provider == "bedrock":
        usage = _mapping(response.get("usage"), "response.usage")
        return Usage(
            _non_negative_int(usage.get("inputTokens"), "usage.inputTokens"),
            _non_negative_int(usage.get("outputTokens"), "usage.outputTokens"),
            _optional_int(usage, "cacheReadInputTokens", "usage.cacheReadInputTokens"),
            _optional_int(usage, "cacheWriteInputTokens", "usage.cacheWriteInputTokens"),
        )
    if provider == "google":
        usage = _mapping(response.get("usageMetadata"), "response.usageMetadata")
        input_total = _non_negative_int(usage.get("promptTokenCount"), "usageMetadata.promptTokenCount")
        cached = _optional_int(usage, "cachedContentTokenCount", "usageMetadata.cachedContentTokenCount")
        if cached > input_total:
            raise VerificationInputError("cached tokens must not exceed total input tokens")
        candidate_tokens = _non_negative_int(usage.get("candidatesTokenCount"), "usageMetadata.candidatesTokenCount")
        reasoning_tokens = _optional_int(usage, "thoughtsTokenCount", "usageMetadata.thoughtsTokenCount")
        tool_input_tokens = _optional_int(usage, "toolUsePromptTokenCount", "usageMetadata.toolUsePromptTokenCount")
        total_tokens = usage.get("totalTokenCount")
        expected_total_tokens = input_total + candidate_tokens + reasoning_tokens + tool_input_tokens
        if (
            total_tokens is not None
            and _non_negative_int(total_tokens, "usageMetadata.totalTokenCount") != expected_total_tokens
        ):
            raise VerificationInputError("usageMetadata.totalTokenCount conflicts with detailed token counts")
        return Usage(
            input_total - cached + tool_input_tokens,
            candidate_tokens + reasoning_tokens,
            cached,
            0,
            reasoning_tokens,
        )
    raise VerificationInputError(f"Unsupported provider {provider!r}")


def _provider_reported_total(provider: str, response: Mapping[str, Any]) -> Decimal | None:
    if provider == "openrouter":
        usage = _mapping(response.get("usage"), "response.usage")
        return _decimal(usage["cost"], "usage.cost") if "cost" in usage and usage["cost"] is not None else None
    if provider == "xai":
        usage = _mapping(response.get("usage"), "response.usage")
        if "cost_in_usd_ticks" not in usage or usage["cost_in_usd_ticks"] is None:
            return None
        ticks = _non_negative_int(usage["cost_in_usd_ticks"], "usage.cost_in_usd_ticks")
        return Decimal(ticks) / Decimal("10000000000")
    return None


def _validate_route(provider: str, route: Mapping[str, Any]) -> None:
    route_provider = _string(route.get("provider"), "route.provider")
    if route_provider != provider:
        raise VerificationInputError("route.provider must equal capture provider")
    url = _string(route.get("url"), "route.url")
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise VerificationInputError("route.url must be a credential-free HTTPS URL")
    if parsed.query or parsed.fragment:
        raise VerificationInputError("route.url must not contain query credentials or fragments")
    host = parsed.hostname.lower()
    valid_host = {
        "anthropic": host == "api.anthropic.com",
        "google": host == "generativelanguage.googleapis.com" or host.endswith(".aiplatform.googleapis.com"),
        "openai": host == "api.openai.com",
        "openrouter": host == "openrouter.ai",
        "xai": host == "api.x.ai",
        "bedrock": bool(re.fullmatch(r"bedrock-runtime\.[a-z0-9-]+\.amazonaws\.com(?:\.cn)?", host)),
    }[provider]
    if not valid_host:
        raise VerificationInputError(f"route.url host is not an approved direct {provider} endpoint")


def _validate_model_provider(provider: str, model: str) -> None:
    prefix = model.split("/", 1)[0]
    if prefix not in _MODEL_PREFIXES[provider]:
        raise VerificationInputError("model prefix does not match capture provider")


def _rate_table(value: Any, field_name: str) -> dict[str, Decimal]:
    table = _mapping(value, field_name)
    missing = [key for key in _RATE_KEYS if key not in table]
    if missing:
        raise VerificationInputError(f"{field_name} is missing required rate buckets: {', '.join(missing)}")
    return {key: _decimal(table[key], f"{field_name}.{key}") for key in _RATE_KEYS}


def _select_rate_table(
    model_rates: Mapping[str, Any],
    usage: Usage,
    capture: Mapping[str, Any],
) -> tuple[dict[str, Decimal], str, str]:
    table_name = "cost_per_1k_tokens"
    rate_tier = "standard"
    threshold = model_rates.get("long_context_token_threshold")
    if threshold is not None:
        parsed_threshold = _non_negative_int(threshold, "long_context_token_threshold")
        if parsed_threshold == 0:
            raise VerificationInputError("long_context_token_threshold must be positive")
        if usage.billable_input_tokens > parsed_threshold:
            table_name = "long_context_cost_per_1k_tokens"
            rate_tier = "long_context"
    rates = _rate_table(model_rates.get(table_name), table_name)

    service_tier = capture.get("service_tier", "default")
    service_tier = _string(service_tier, "service_tier")
    if service_tier not in {"default", "auto", "standard"}:
        service_field = (
            "long_context_service_tier_cost_per_1k_tokens"
            if rate_tier == "long_context"
            else "service_tier_cost_per_1k_tokens"
        )
        service_tables = _mapping(model_rates.get(service_field), service_field)
        if service_tier not in service_tables:
            raise VerificationInputError(f"rate source has no exact {service_tier!r} service-tier rates")
        rates = _rate_table(service_tables[service_tier], f"{service_field}.{service_tier}")
    return rates, rate_tier, service_tier


def _selected_rates(
    *,
    rate_source: Mapping[str, Any],
    rate_source_file: str,
    provider: str,
    model: str,
    usage: Usage,
    capture: Mapping[str, Any],
) -> SelectedRates:
    file_name = Path(rate_source_file).name
    if rate_source.get("schema_version") == RATE_CARD_SCHEMA:
        source_meta = _mapping(rate_source.get("rate_source"), "rate_source")
        models = _mapping(rate_source.get("models"), "models")
        model_rates = _mapping(models.get(model), f"models.{model}")
        if _string(model_rates.get("provider"), f"models.{model}.provider") != provider:
            raise VerificationInputError("rate-card provider does not match capture provider")
        source = {
            "kind": "rate_card",
            "file": file_name,
            "id": _string(source_meta.get("id"), "rate_source.id"),
            "source": _string(source_meta.get("source"), "rate_source.source"),
            "captured_at": _string(source_meta.get("captured_at"), "rate_source.captured_at"),
        }
    elif isinstance(rate_source.get("schema_version"), int):
        snapshot = _mapping(rate_source.get("snapshot"), "snapshot")
        facts = _mapping(snapshot.get("facts"), "snapshot.facts")
        discovered = _mapping(snapshot.get("discovered"), "snapshot.discovered")
        raw_model_rates = facts.get(model, discovered.get(model))
        model_rates = _mapping(raw_model_rates, f"snapshot rates for {model}")
        provenance = _mapping(snapshot.get("provenance"), "snapshot.provenance")
        source = {
            "kind": "agentflow_catalog_snapshot",
            "file": file_name,
            "id": _string(snapshot.get("snapshot_id"), "snapshot.snapshot_id"),
            "captured_at": _string(snapshot.get("fetched_at"), "snapshot.fetched_at"),
            "model_provenance": _string(provenance.get(model), f"snapshot.provenance.{model}"),
        }
    else:
        raise VerificationInputError("rate source schema_version is unsupported")

    rates, rate_tier, service_tier = _select_rate_table(model_rates, usage, capture)
    return SelectedRates(rates=rates, source=source, rate_tier=rate_tier, service_tier=service_tier)


def _expected_total(provider: str, usage: Usage, rates: dict[str, Decimal], capture: Mapping[str, Any]) -> Decimal:
    cache_write_rate = rates["cache_write"]
    cache_write_ttl = capture.get("cache_write_ttl", "5m")
    if cache_write_ttl not in {"5m", "1h"}:
        raise VerificationInputError("cache_write_ttl must be '5m' or '1h'")
    if cache_write_ttl == "1h" and provider in {"anthropic", "bedrock"}:
        cache_write_rate = rates["input"] * 2
    return (
        Decimal(usage.input_tokens) * rates["input"]
        + Decimal(usage.output_tokens) * rates["output"]
        + Decimal(usage.cached_input_tokens) * rates["cached"]
        + Decimal(usage.cache_write_input_tokens) * cache_write_rate
    ) / Decimal(1000)


def _correlation_ids(capture: Mapping[str, Any], response: Mapping[str, Any]) -> dict[str, str]:
    correlations: dict[str, str] = {}

    def add(target_key: str, value: Any, field_name: str) -> None:
        parsed = _string(value, field_name)
        existing = correlations.get(target_key)
        if existing is not None and existing != parsed:
            raise VerificationInputError(f"capture has conflicting correlation IDs for {target_key}")
        correlations[target_key] = parsed

    for source_key, target_key in _CORRELATION_FIELDS.items():
        value = response.get(source_key)
        if value is not None:
            add(target_key, value, f"response.{source_key}")
    headers = _mapping(capture.get("response_headers", {}), "response_headers")
    for key, value in headers.items():
        target_key = _CORRELATION_HEADERS.get(key.lower())
        if target_key is not None:
            add(target_key, value, f"response_headers.{key}")
    return dict(sorted(correlations.items()))


def _json_object(raw: bytes, field_name: str) -> Mapping[str, Any]:
    def object_from_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        value: dict[str, Any] = {}
        for key, item in pairs:
            if key in value:
                raise VerificationInputError(f"{field_name} contains duplicate field {key!r}")
            value[key] = item
        return value

    def reject_non_standard_constant(value: str) -> None:
        raise VerificationInputError(f"{field_name} contains non-standard JSON number {value!r}")

    try:
        value = json.loads(
            raw,
            parse_float=Decimal,
            object_pairs_hook=object_from_pairs,
            parse_constant=reject_non_standard_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise VerificationInputError(f"{field_name} must be valid UTF-8 JSON") from exc
    return _mapping(value, field_name)


def _billing_evidence(
    raw: bytes | None,
    *,
    provider: str,
    model: str,
    capture_correlations: Mapping[str, str],
) -> BillingEvidence | None:
    if raw is None:
        return None
    if provider != "openrouter":
        raise VerificationInputError(
            f"no request-correlated provider-native billing importer is available for {provider}"
        )

    evidence = _json_object(raw, "billing_evidence")
    _exact_keys(evidence, {"data"}, "billing_evidence OpenRouter generation response")
    record = _mapping(evidence.get("data"), "billing_evidence.data")
    record_id = _string(record.get("id"), "billing_evidence.data.id")
    generation_ids = [
        value for key in ("x_generation_id", "response_id") if (value := capture_correlations.get(key)) is not None
    ]
    if not generation_ids or any(value != record_id for value in generation_ids):
        raise VerificationInputError("billing_evidence generation ID must match the provider capture")

    native_model = _string(record.get("model"), "billing_evidence.data.model")
    expected_native_model = model.removeprefix("openrouter/")
    if native_model != expected_native_model:
        raise VerificationInputError("billing_evidence model must match capture model")

    provider_record_ids = {"generation_id": record_id}
    request_id = record.get("request_id")
    captured_request_ids = [
        value for key in ("x_request_id", "request_id") if (value := capture_correlations.get(key)) is not None
    ]
    if request_id is not None:
        parsed_request_id = _string(request_id, "billing_evidence.data.request_id")
        if captured_request_ids and any(value != parsed_request_id for value in captured_request_ids):
            raise VerificationInputError("billing_evidence request ID must match the provider capture")
        provider_record_ids["request_id"] = parsed_request_id

    total = _provider_json_decimal(record.get("total_cost"), "billing_evidence.data.total_cost")
    if (
        record.get("usage") is not None
        and _provider_json_decimal(record["usage"], "billing_evidence.data.usage") != total
    ):
        raise VerificationInputError("billing_evidence has conflicting provider charge fields")
    return BillingEvidence(
        provider=provider,
        total_usd=total,
        importer=_OPENROUTER_EVIDENCE_IMPORTER,
        provider_record_ids=provider_record_ids,
        raw_source_sha256=hashlib.sha256(raw).hexdigest(),
    )


def _delta(left: Decimal | None, right: Decimal | None) -> str | None:
    return str(left - right) if left is not None and right is not None else None


def build_report(
    *,
    capture: Mapping[str, Any],
    rate_source: Mapping[str, Any],
    rate_source_file: str,
    billing_evidence_raw: bytes | None = None,
    persisted_total_usd: Decimal | None = None,
    tolerance_usd: Decimal = DEFAULT_TOLERANCE_USD,
) -> dict[str, Any]:
    """Validate one capture and return its redacted offline verification report."""
    capture = _mapping(capture, "capture")
    rate_source = _mapping(rate_source, "rate source")
    if capture.get("schema_version") != CAPTURE_SCHEMA:
        raise VerificationInputError("capture schema_version is unsupported")
    provider = _string(capture.get("provider"), "provider")
    if provider not in _PROVIDERS:
        raise VerificationInputError(f"Unsupported provider {provider!r}")
    model = _string(capture.get("model"), "model")
    _validate_model_provider(provider, model)
    _validate_route(provider, _mapping(capture.get("route"), "route"))
    response = _mapping(capture.get("response"), "response")
    usage = _extract_usage(provider, response)
    provider_total = _provider_reported_total(provider, response)
    correlations = _correlation_ids(capture, response)
    evidence = _billing_evidence(
        billing_evidence_raw,
        provider=provider,
        model=model,
        capture_correlations=correlations,
    )
    persisted_total = None if persisted_total_usd is None else _decimal(persisted_total_usd, "persisted_total_usd")
    tolerance = _decimal(tolerance_usd, "tolerance_usd")

    selected = _selected_rates(
        rate_source=rate_source,
        rate_source_file=rate_source_file,
        provider=provider,
        model=model,
        usage=usage,
        capture=capture,
    )
    expected = _expected_total(provider, usage, selected.rates, capture)
    failed_checks: list[str] = []
    evidence_total = None if evidence is None else evidence.total_usd
    receipt_matches_evidence = provider_total is None or evidence_total is None or provider_total == evidence_total
    if not receipt_matches_evidence:
        failed_checks.append("provider_receipt_matches_native_evidence")

    provider_truth = evidence_total if evidence_total is not None else provider_total
    if evidence_total is not None:
        provider_truth_kind = "provider_native_billing_record"
    elif provider_total is not None:
        provider_truth_kind = "response_receipt"
    else:
        provider_truth_kind = None
    provider_charge_verified = provider_truth is not None and receipt_matches_evidence
    if provider_truth is None:
        failed_checks.append("provider_charge_present")
    rate_card_reconciled = None if provider_truth is None else abs(expected - provider_truth) <= tolerance
    if rate_card_reconciled is False:
        failed_checks.append("rate_card_matches_provider_charge")
    persistence_reconciled = (
        None if persisted_total is None or provider_truth is None else provider_truth == persisted_total
    )
    if persistence_reconciled is False:
        failed_checks.append("provider_charge_matches_persisted")

    return {
        "schema_version": REPORT_SCHEMA,
        "mode": "offline_replay",
        "provider": provider,
        "model": model,
        "capture": {
            "schema_version": CAPTURE_SCHEMA,
            "captured_at": _string(capture.get("captured_at"), "captured_at"),
            "route_verified": True,
        },
        "rate_source": selected.source,
        "rate_basis": {
            "rate_tier": selected.rate_tier,
            "service_tier": selected.service_tier,
            "cost_per_1k_tokens_usd": {key: str(selected.rates[key]) for key in _RATE_KEYS},
        },
        "usage": usage.as_report(),
        "expected_rate_card_total_usd": str(expected),
        "provider_reported_total_usd": None if provider_total is None else str(provider_total),
        "billing_evidence": None if evidence is None else evidence.as_report(),
        "provider_truth_total_usd": None if provider_truth is None else str(provider_truth),
        "provider_truth_kind": provider_truth_kind,
        "persisted_total_usd": None if persisted_total is None else str(persisted_total),
        "deltas_usd": {
            "expected_vs_provider_reported": _delta(expected, provider_total),
            "expected_vs_billing_evidence": _delta(expected, evidence_total),
            "expected_vs_provider_truth": _delta(expected, provider_truth),
            "expected_vs_persisted": _delta(expected, persisted_total),
            "provider_reported_vs_billing_evidence": _delta(provider_total, evidence_total),
            "provider_truth_vs_persisted": _delta(provider_truth, persisted_total),
        },
        "tolerance_usd": str(tolerance),
        "correlation_ids": correlations,
        "provider_charge_verified": provider_charge_verified,
        "rate_card_reconciled": rate_card_reconciled,
        "persistence_reconciled": persistence_reconciled,
        "failed_checks": failed_checks,
        "pass": not failed_checks,
    }


def _load_json(path: Path, label: str) -> Mapping[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"), parse_float=Decimal)
    except OSError as exc:
        raise VerificationInputError(f"Unable to read {label} file") from exc
    except json.JSONDecodeError as exc:
        raise VerificationInputError(f"{label} file is not valid JSON") from exc
    return _mapping(value, label)


def _load_bytes(path: Path, label: str) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise VerificationInputError(f"Unable to read {label} file") from exc


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture", required=True, type=Path, help="sanitized direct-provider capture JSON")
    parser.add_argument("--rate-source", required=True, type=Path, help="catalog snapshot or explicit rate card JSON")
    parser.add_argument(
        "--billing-evidence",
        type=Path,
        help="raw provider-native billing API response JSON",
    )
    parser.add_argument("--persisted-total-usd", help="total read from AgentFlow persistence")
    parser.add_argument("--tolerance-usd", default=str(DEFAULT_TOLERANCE_USD))
    parser.add_argument("--output", type=Path, help="write the JSON report to this file instead of stdout")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        capture = _load_json(args.capture, "capture")
        rate_source = _load_json(args.rate_source, "rate source")
        evidence_raw = None if args.billing_evidence is None else _load_bytes(args.billing_evidence, "billing evidence")
        persisted = (
            None if args.persisted_total_usd is None else _decimal(args.persisted_total_usd, "persisted_total_usd")
        )
        report = build_report(
            capture=capture,
            rate_source=rate_source,
            rate_source_file=str(args.rate_source),
            billing_evidence_raw=evidence_raw,
            persisted_total_usd=persisted,
            tolerance_usd=_decimal(args.tolerance_usd, "tolerance_usd"),
        )
        exit_code = 0 if report["pass"] else 1
    except VerificationInputError as exc:
        report = {
            "schema_version": REPORT_SCHEMA,
            "mode": "offline_replay",
            "pass": False,
            "error": {"type": "invalid_input", "message": str(exc)},
        }
        exit_code = 2

    serialized = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output is None:
        sys.stdout.write(serialized)
    else:
        try:
            args.output.write_text(serialized, encoding="utf-8")
        except OSError:
            sys.stderr.write("Unable to write verification report\n")
            return 2
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
