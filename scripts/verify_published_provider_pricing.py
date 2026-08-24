#!/usr/bin/env python3
"""Verify reviewed direct-provider rates against first-party pricing pages.

Operator/CI tool only. Provider availability never depends on this check: the
reviewed rate cards are code-owned literals, and this script exists to fail the
nightly contract job when a vendor changes a published price so an operator can
re-review the card through ``scripts/import_provider_rate_card.py``.
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
from decimal import Decimal
import hashlib
from html.parser import HTMLParser
import json
import re
import sys

import httpx

from framework.billing.published_pricing_sources import (
    ANTHROPIC_PRICING_URL,
    GOOGLE_PRICING_URL,
    OPENAI_MODEL_PRICING_URL,
    XAI_TTS_PRICING_URL,
    XAI_TTS_UNIT_PRICE,
)
from framework.llm.model_registry import canonical_rate_string, get_code_model_spec, get_published_batch_rates

_OPENAI_MODELS = (
    "gpt-5.6-sol",
    "gpt-5.6-terra",
    "gpt-5.6-luna",
    "gpt-5.5",
    "gpt-5.5-pro",
    "gpt-5.4",
    "gpt-5.4-mini",
    "gpt-5.4-nano",
)
_ANTHROPIC_MODEL_LABELS = {
    "anthropic/claude-fable-5": "Claude Fable 5",
    "anthropic/claude-mythos-5": "Claude Mythos 5",
    "anthropic/claude-opus-5": "Claude Opus 5",
    "anthropic/claude-sonnet-5": "Claude Sonnet 5",
    "anthropic/claude-sonnet-4-20250514": "Claude Sonnet 4",
    "anthropic/claude-opus-4-20250522": "Claude Opus 4",
    "anthropic/claude-opus-4-1-20250805": "Claude Opus 4.1",
    "anthropic/claude-opus-4-5-20251101": "Claude Opus 4.5",
    "anthropic/claude-opus-4-6": "Claude Opus 4.6",
    "anthropic/claude-sonnet-4-6": "Claude Sonnet 4.6",
    "anthropic/claude-opus-4-7": "Claude Opus 4.7",
    "anthropic/claude-opus-4-8": "Claude Opus 4.8",
    "anthropic/claude-sonnet-4-5-20250929": "Claude Sonnet 4.5",
    "anthropic/claude-haiku-4-5-20251001": "Claude Haiku 4.5",
}
_GOOGLE_MODELS = (
    "gemini-3.1-pro-preview",
    "gemini-3-flash-preview",
    "gemini-3.5-flash",
    "gemini-3.1-flash-lite",
    "gemini-2.5-pro",
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
)
_MILLION_TO_THOUSAND = Decimal("1000")
_PRICE_RE = re.compile(r"^\$([0-9]+(?:\.[0-9]+)?)")


class ProviderPublishedPricingError(RuntimeError):
    """A first-party pricing page cannot prove the reviewed rate card."""


@dataclass(frozen=True, slots=True)
class ProviderPublishedPricingResult:
    """Verified source versions and provider-scoped failures from one refresh."""

    versions: dict[str, str]
    errors: dict[str, str]


@dataclass(frozen=True, slots=True)
class _PublishedRates:
    input: Decimal
    output: Decimal
    cached: Decimal
    cache_write: Decimal
    cache_write_1h: Decimal | None = None
    long_input: Decimal | None = None
    long_output: Decimal | None = None
    long_cached: Decimal | None = None
    long_cache_write: Decimal | None = None
    batch_input: Decimal | None = None
    batch_output: Decimal | None = None
    batch_cached: Decimal | None = None
    batch_cache_write: Decimal | None = None
    batch_cache_write_1h: Decimal | None = None
    long_batch_input: Decimal | None = None
    long_batch_output: Decimal | None = None
    long_batch_cached: Decimal | None = None
    long_batch_cache_write: Decimal | None = None

    def payload(self) -> dict[str, str]:
        values = {
            "input": self.input,
            "output": self.output,
            "cached": self.cached,
            "cache_write": self.cache_write,
            "cache_write_1h": self.cache_write_1h,
            "long_input": self.long_input,
            "long_output": self.long_output,
            "long_cached": self.long_cached,
            "long_cache_write": self.long_cache_write,
            "batch_input": self.batch_input,
            "batch_output": self.batch_output,
            "batch_cached": self.batch_cached,
            "batch_cache_write": self.batch_cache_write,
            "batch_cache_write_1h": self.batch_cache_write_1h,
            "long_batch_input": self.long_batch_input,
            "long_batch_output": self.long_batch_output,
            "long_batch_cached": self.long_batch_cached,
            "long_batch_cache_write": self.long_batch_cache_write,
        }
        return {key: canonical_rate_string(value) for key, value in values.items() if value is not None}


class _VisibleTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        if normalized := " ".join(data.split()):
            self.parts.append(normalized)


def _visible_parts(content: str) -> list[str]:
    parser = _VisibleTextParser()
    parser.feed(content)
    return parser.parts


def _usd_per_thousand(raw: str) -> Decimal:
    match = _PRICE_RE.match(raw)
    if match is None:
        raise ProviderPublishedPricingError(f"Published price {raw!r} is not an exact USD amount")
    return Decimal(match.group(1)) / _MILLION_TO_THOUSAND


def _value_after(parts: list[str], label: str, *, start: int, stop: int) -> Decimal:
    try:
        label_index = parts.index(label, start, stop)
    except ValueError as exc:
        raise ProviderPublishedPricingError(f"Published pricing block omitted {label!r}") from exc
    for raw in parts[label_index + 1 : stop]:
        if _PRICE_RE.match(raw):
            return _usd_per_thousand(raw)
    raise ProviderPublishedPricingError(f"Published pricing block omitted a USD value for {label!r}")


def _all_values_after(parts: list[str], label: str, *, start: int, stop: int) -> list[Decimal]:
    try:
        label_index = parts.index(label, start, stop)
    except ValueError as exc:
        raise ProviderPublishedPricingError(f"Published pricing block omitted {label!r}") from exc
    next_labels = {
        "Input price",
        "Input price (text, image, video)",
        "Output price (including thinking tokens)",
        "Context caching price",
        "Grounding with Google Search",
        "Batch",
    }
    values: list[Decimal] = []
    for raw in parts[label_index + 1 : stop]:
        if raw in next_labels:
            break
        if _PRICE_RE.match(raw):
            values.append(_usd_per_thousand(raw))
    if not values:
        raise ProviderPublishedPricingError(f"Published pricing block omitted a USD value for {label!r}")
    return values


def _openai_rates(model: str, content: str) -> _PublishedRates:
    def table_row(tier: str) -> tuple[Decimal | None, ...]:
        marker = f"### {tier} pricing data"
        try:
            section = content.split(marker, 1)[1].split("\n### ", 1)[0]
        except IndexError as exc:
            raise ProviderPublishedPricingError(f"OpenAI {tier.lower()} pricing table is missing") from exc
        for line in section.splitlines():
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            if cells and cells[0].split(" (", 1)[0] == model:
                if len(cells) != 9:
                    raise ProviderPublishedPricingError(f"OpenAI pricing row for {model!r} is incomplete")
                return tuple(_usd_per_thousand(value) if value != "-" else None for value in cells[1:])
        raise ProviderPublishedPricingError(f"OpenAI {tier.lower()} pricing table omitted {model!r}")

    standard = table_row("Standard")
    input_rate = standard[0]
    output_rate = standard[3]
    if input_rate is None or output_rate is None:
        raise ProviderPublishedPricingError(f"OpenAI {model!r} standard pricing cells are missing")
    cached_rate = standard[1]
    cache_write_rate = standard[2]
    cached_rate = cached_rate if cached_rate is not None else input_rate
    cache_write_rate = cache_write_rate if cache_write_rate is not None else input_rate
    spec = get_code_model_spec(f"openai/{model}")
    long = standard[4:]
    if spec.long_context_token_threshold is not None and (long[0] is None or long[3] is None):
        raise ProviderPublishedPricingError(f"OpenAI {model!r} long-context pricing cells are missing")
    long_input = long[0]
    long_output = long[3]
    long_cached = long[1] if long[1] is not None else long_input
    long_cache_write = long[2] if long[2] is not None else long_input
    batch_row = table_row("Batch")
    batch = batch_row[:4] if all(value is not None for value in batch_row[:4]) else None
    long_batch = batch_row[4:] if all(value is not None for value in batch_row[4:]) else None
    return _PublishedRates(
        input_rate,
        output_rate,
        cached_rate,
        cache_write_rate,
        long_input=long_input,
        long_output=long_output,
        long_cached=long_cached,
        long_cache_write=long_cache_write,
        batch_input=batch[0] if batch is not None else None,
        batch_output=batch[3] if batch is not None else None,
        batch_cached=batch[1] if batch is not None else None,
        batch_cache_write=batch[2] if batch is not None else None,
        long_batch_input=long_batch[0] if long_batch is not None else None,
        long_batch_output=long_batch[3] if long_batch is not None else None,
        long_batch_cached=long_batch[1] if long_batch is not None else None,
        long_batch_cache_write=long_batch[2] if long_batch is not None else None,
    )


def _anthropic_rates(parts: list[str], label: str) -> _PublishedRates:
    table_start = next(
        (
            index
            for index, value in enumerate(parts)
            if value.startswith("The following table shows pricing for all Claude models")
        ),
        None,
    )
    if table_start is None:
        raise ProviderPublishedPricingError("Anthropic pricing table is missing")
    start = next(
        (
            index
            for index, value in enumerate(parts[table_start:], start=table_start)
            if value == label or value.startswith(f"{label} (")
        ),
        None,
    )
    if start is None:
        raise ProviderPublishedPricingError(f"Anthropic pricing table omitted {label!r}")
    values = tuple(_usd_per_thousand(raw) for raw in parts[start + 1 : start + 16] if _PRICE_RE.match(raw))[:5]
    if len(values) != 5:
        raise ProviderPublishedPricingError(f"Anthropic pricing row for {label!r} is incomplete")
    input_rate, cache_write, cache_write_1h, cached_rate, output_rate = values
    try:
        batch_start = parts.index("Batch processing", start)
    except ValueError as exc:
        raise ProviderPublishedPricingError("Anthropic batch pricing table is missing") from exc
    batch_row = next(
        (
            index
            for index, value in enumerate(parts[batch_start:], start=batch_start)
            if value == label or value.startswith(f"{label} (")
        ),
        None,
    )
    if batch_row is None:
        raise ProviderPublishedPricingError(f"Anthropic batch pricing table omitted {label!r}")
    batch_values = tuple(
        _usd_per_thousand(raw) for raw in parts[batch_row + 1 : batch_row + 8] if _PRICE_RE.match(raw)
    )[:2]
    if len(batch_values) != 2 or not any("multipliers stack" in part for part in parts[batch_start:]):
        raise ProviderPublishedPricingError(f"Anthropic batch pricing evidence for {label!r} is incomplete")
    batch_input, batch_output = batch_values
    return _PublishedRates(
        input_rate,
        output_rate,
        cached_rate,
        cache_write,
        cache_write_1h=cache_write_1h,
        batch_input=batch_input,
        batch_output=batch_output,
        batch_cached=cached_rate / 2,
        batch_cache_write=cache_write / 2,
        batch_cache_write_1h=cache_write_1h / 2,
    )


def _google_rates(parts: list[str], model: str) -> _PublishedRates:
    try:
        model_index = parts.index(model)
        start = parts.index("Standard", model_index)
        stop = parts.index("Batch", start)
    except ValueError as exc:
        raise ProviderPublishedPricingError(f"Google pricing table for {model!r} is missing") from exc
    input_label = (
        "Input price (text, image, video)" if "Input price (text, image, video)" in parts[start:stop] else "Input price"
    )
    input_rates = _all_values_after(parts, input_label, start=start, stop=stop)
    output_rates = _all_values_after(parts, "Output price (including thinking tokens)", start=start, stop=stop)
    cached_rates = _all_values_after(parts, "Context caching price", start=start, stop=stop)
    spec = get_code_model_spec(f"gemini/{model}")
    long_input = input_rates[1] if spec.long_context_token_threshold is not None and len(input_rates) > 1 else None
    long_output = output_rates[1] if spec.long_context_token_threshold is not None and len(output_rates) > 1 else None
    long_cached = cached_rates[1] if spec.long_context_token_threshold is not None and len(cached_rates) > 1 else None
    if spec.long_context_token_threshold is not None and None in {long_input, long_output, long_cached}:
        raise ProviderPublishedPricingError(f"Google pricing table for {model!r} omitted long-context rates")
    batch_start = stop
    batch_stop = min(
        (
            parts.index(heading, batch_start + 1)
            for heading in ("Flex", "Priority")
            if heading in parts[batch_start + 1 :]
        ),
        default=len(parts),
    )
    batch_input_rates = _all_values_after(parts, input_label, start=batch_start, stop=batch_stop)
    batch_output_rates = _all_values_after(
        parts, "Output price (including thinking tokens)", start=batch_start, stop=batch_stop
    )
    batch_cached_rates = _all_values_after(parts, "Context caching price", start=batch_start, stop=batch_stop)
    published_batch_rates, _ = get_published_batch_rates(f"gemini/{model}")
    return _PublishedRates(
        input_rates[0],
        output_rates[0],
        cached_rates[0],
        input_rates[0],
        long_input=long_input,
        long_output=long_output,
        long_cached=long_cached,
        long_cache_write=long_input,
        batch_input=batch_input_rates[0] if published_batch_rates is not None else None,
        batch_output=batch_output_rates[0] if published_batch_rates is not None else None,
        batch_cached=batch_cached_rates[0] if published_batch_rates is not None else None,
        long_batch_input=batch_input_rates[1] if published_batch_rates is not None and long_input is not None else None,
        long_batch_output=(
            batch_output_rates[1] if published_batch_rates is not None and long_output is not None else None
        ),
        long_batch_cached=(
            batch_cached_rates[1] if published_batch_rates is not None and long_cached is not None else None
        ),
    )


def _xai_tts_price(parts: list[str]) -> Decimal:
    try:
        start = parts.index("Per 1M chars")
    except ValueError as exc:
        raise ProviderPublishedPricingError("xAI TTS pricing table is missing") from exc
    evidence = parts[start + 1 : start + 3]
    if len(evidence) != 2:
        raise ProviderPublishedPricingError("xAI TTS pricing table omitted its price or unit")
    raw_price, unit = evidence
    if unit != "/ 1M chars":
        raise ProviderPublishedPricingError("xAI TTS pricing unit is not exactly 1M characters")
    match = _PRICE_RE.match(raw_price)
    if match is None:
        raise ProviderPublishedPricingError("xAI TTS pricing table omitted its price")
    price = Decimal(match.group(1))
    if price != XAI_TTS_UNIT_PRICE:
        raise ProviderPublishedPricingError(
            f"xAI published pricing changed for xai/tts: expected={XAI_TTS_UNIT_PRICE}, published={price}"
        )
    return price


def _expected_rates(model_id: str) -> _PublishedRates:
    spec = get_code_model_spec(model_id)
    rates = spec.cost_per_1k_tokens
    if rates is None:
        raise ProviderPublishedPricingError(f"Reviewed model {model_id!r} has no code rate card")
    long_rates = spec.long_context_cost_per_1k_tokens
    cache_write_1h = rates["input"] * 2 if spec.provider == "anthropic" else None
    batch_rates, long_batch_rates = get_published_batch_rates(model_id)
    return _PublishedRates(
        rates["input"],
        rates["output"],
        rates["cached"],
        rates["cache_write"],
        cache_write_1h=cache_write_1h,
        long_input=long_rates["input"] if long_rates is not None else None,
        long_output=long_rates["output"] if long_rates is not None else None,
        long_cached=long_rates["cached"] if long_rates is not None else None,
        long_cache_write=long_rates["cache_write"] if long_rates is not None else None,
        batch_input=batch_rates["input"] if batch_rates is not None else None,
        batch_output=batch_rates["output"] if batch_rates is not None else None,
        batch_cached=batch_rates["cached"] if batch_rates is not None else None,
        batch_cache_write=batch_rates["cache_write"] if batch_rates is not None and spec.provider != "google" else None,
        batch_cache_write_1h=(
            batch_rates["input"] * 2 if batch_rates is not None and spec.provider == "anthropic" else None
        ),
        long_batch_input=long_batch_rates["input"] if long_batch_rates is not None else None,
        long_batch_output=long_batch_rates["output"] if long_batch_rates is not None else None,
        long_batch_cached=long_batch_rates["cached"] if long_batch_rates is not None else None,
        long_batch_cache_write=(
            long_batch_rates["cache_write"] if long_batch_rates is not None and spec.provider != "google" else None
        ),
    )


def _verify(provider: str, actual: dict[str, _PublishedRates]) -> str:
    for model_id, published in actual.items():
        expected = _expected_rates(model_id)
        if published != expected:
            raise ProviderPublishedPricingError(
                f"{provider} published pricing changed for {model_id}: "
                f"expected={expected.payload()}, published={published.payload()}"
            )
    payload = {model_id: rates.payload() for model_id, rates in sorted(actual.items())}
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return f"sha256:{digest}"


async def verify_reviewed_provider_pricing(client: httpx.AsyncClient) -> ProviderPublishedPricingResult:
    """Verify each first-party pricing source without coupling provider availability."""
    providers = ("openai", "anthropic", "google", "xai_tts")
    responses = await asyncio.gather(
        client.get(OPENAI_MODEL_PRICING_URL),
        client.get(ANTHROPIC_PRICING_URL),
        client.get(GOOGLE_PRICING_URL),
        client.get(XAI_TTS_PRICING_URL),
        return_exceptions=True,
    )
    versions: dict[str, str] = {}
    errors: dict[str, str] = {}
    for provider, response in zip(providers, responses, strict=True):
        if isinstance(response, asyncio.CancelledError):
            raise response
        if isinstance(response, Exception):
            errors[provider] = str(response)
            continue
        try:
            response.raise_for_status()
            if provider == "openai":
                rates = {f"openai/{model}": _openai_rates(model, response.text) for model in _OPENAI_MODELS}
                versions[provider] = _verify("OpenAI", rates)
            elif provider == "anthropic":
                parts = _visible_parts(response.text)
                rates = {
                    model_id: _anthropic_rates(parts, label) for model_id, label in _ANTHROPIC_MODEL_LABELS.items()
                }
                versions[provider] = _verify("Anthropic", rates)
            elif provider == "google":
                parts = _visible_parts(response.text)
                rates = {f"gemini/{model}": _google_rates(parts, model) for model in _GOOGLE_MODELS}
                versions[provider] = _verify("Google", rates)
            else:
                price = _xai_tts_price(_visible_parts(response.text))
                payload = json.dumps(
                    {"xai/tts": {"input_characters_per_1m": canonical_rate_string(price)}},
                    sort_keys=True,
                    separators=(",", ":"),
                )
                versions[provider] = f"sha256:{hashlib.sha256(payload.encode()).hexdigest()}"
        except (ProviderPublishedPricingError, httpx.HTTPError) as exc:
            errors[provider] = str(exc)
    return ProviderPublishedPricingResult(versions=versions, errors=errors)


_FETCH_TIMEOUT_SECONDS = 30.0


async def _run() -> int:
    async with httpx.AsyncClient(timeout=_FETCH_TIMEOUT_SECONDS, follow_redirects=False) as client:
        result = await verify_reviewed_provider_pricing(client)
    for provider, version in sorted(result.versions.items()):
        print(f"ok      {provider}: {version}")
    for provider, error in sorted(result.errors.items()):
        print(f"DRIFT   {provider}: {error}", file=sys.stderr)
    return 1 if result.errors else 0


def main() -> int:
    argparse.ArgumentParser(description=__doc__).parse_args()
    return asyncio.run(_run())


if __name__ == "__main__":
    raise SystemExit(main())
