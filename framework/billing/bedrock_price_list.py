"""Import exact, region-qualified Bedrock token rates from first-party AWS sources."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import hashlib
from html.parser import HTMLParser
import json
import re
from typing import Any

import httpx

AWS_BEDROCK_PRICE_LIST_URL = (
    "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonBedrockFoundationModels/current/index.json"
)
AWS_BEDROCK_PRICING_PAGE_URL = "https://aws.amazon.com/bedrock/pricing/"
AWS_BEDROCK_RATE_CARD_SOURCE = f"{AWS_BEDROCK_PRICE_LIST_URL} + {AWS_BEDROCK_PRICING_PAGE_URL}"

_MODEL_ID_BY_AWS_SERVICE_NAME = {
    "Claude Sonnet 4 (Amazon Bedrock Edition)": "bedrock/anthropic.claude-sonnet-4-20250514-v1:0",
    "Claude 3.7 Sonnet (Amazon Bedrock Edition)": "bedrock/anthropic.claude-3-7-sonnet-20250219-v1:0",
    "Claude 3.5 Sonnet v2 (Amazon Bedrock Edition)": "bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0",
    "Claude 3.5 Haiku (Amazon Bedrock Edition)": "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0",
}
_SUPPORTED_MODEL_IDS = frozenset(_MODEL_ID_BY_AWS_SERVICE_NAME.values())
_EXTENDED_ACCESS_MODEL_ID = "bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0"
_EXTENDED_ACCESS_EFFECTIVE_DATE = "2025-12-01"
_AWS_REGION_BY_PRICING_LABEL = {
    "US East (N. Virginia)": "us-east-1",
    "US East (Ohio)": "us-east-2",
    "US West (Oregon)": "us-west-2",
}
_REQUIRED_METERS = frozenset({"input_tokens", "output_tokens", "cached_input_tokens", "cache_write_input_tokens"})
_AWS_REGION_RE = re.compile(r"^[a-z]{2}(?:-gov)?-[a-z0-9-]+-\d+$")


class BedrockPriceListError(RuntimeError):
    """AWS pricing data could not produce a complete exact Bedrock rate set."""


def is_exact_bedrock_source_version(value: object) -> bool:
    """Return whether a version identifies one validated importer output."""
    if not isinstance(value, str):
        return False
    prefix = "AmazonBedrockFoundationModels@"
    separator = f";pricing-page-extended-access@{_EXTENDED_ACCESS_EFFECTIVE_DATE};sha256:"
    if not value.startswith(prefix) or value.count(separator) != 1:
        return False
    publication_date, digest = value[len(prefix) :].split(separator, 1)
    return bool(publication_date) and ";" not in publication_date and bool(re.fullmatch(r"[0-9a-f]{24}", digest))


@dataclass(frozen=True, slots=True)
class BedrockImportedRate:
    model: str
    source_region: str
    routing_type: str
    service_tier: str
    meter: str
    cache_ttl: str | None
    unit_price_per_million: Decimal

    def to_payload(self) -> dict[str, str]:
        payload = {
            "model": self.model,
            "source_region": self.source_region,
            "routing_type": self.routing_type,
            "service_tier": self.service_tier,
            "meter": self.meter,
            "unit_price_per_million": format(self.unit_price_per_million, "f"),
        }
        if self.cache_ttl is not None:
            payload["cache_ttl"] = self.cache_ttl
        return payload

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> BedrockImportedRate:
        try:
            price = Decimal(payload["unit_price_per_million"])
            rate = cls(
                model=payload["model"],
                source_region=payload["source_region"],
                routing_type=payload["routing_type"],
                service_tier=payload["service_tier"],
                meter=payload["meter"],
                cache_ttl=payload.get("cache_ttl"),
                unit_price_per_million=price,
            )
        except (InvalidOperation, KeyError, TypeError) as exc:
            raise BedrockPriceListError("Persisted Bedrock rate payload is invalid") from exc
        _validate_rate(rate)
        return rate


@dataclass(frozen=True, slots=True)
class BedrockPriceListSnapshot:
    source_version: str
    rates: tuple[BedrockImportedRate, ...]

    def __post_init__(self) -> None:
        _validate_snapshot(self)


class _VisibleTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        if stripped := data.strip():
            self.parts.append(stripped)


def _validate_rate(rate: BedrockImportedRate) -> None:
    if rate.model not in _SUPPORTED_MODEL_IDS:
        raise BedrockPriceListError("AWS Bedrock rate has an unsupported canonical model ID")
    if _AWS_REGION_RE.fullmatch(rate.source_region) is None:
        raise BedrockPriceListError("AWS Bedrock rate has an invalid source region")
    if rate.routing_type not in {"in_region", "geo", "global"}:
        raise BedrockPriceListError("AWS Bedrock rate has an unsupported routing type")
    if rate.service_tier != "default":
        raise BedrockPriceListError("AWS Bedrock importer currently accepts only standard on-demand rates")
    if rate.meter not in _REQUIRED_METERS:
        raise BedrockPriceListError("AWS Bedrock rate has an unsupported token meter")
    if rate.cache_ttl is not None and (rate.meter != "cache_write_input_tokens" or rate.cache_ttl not in {"5m", "1h"}):
        raise BedrockPriceListError("AWS Bedrock rate has invalid cache TTL metadata")
    if rate.meter == "cache_write_input_tokens" and rate.cache_ttl is None:
        raise BedrockPriceListError("AWS Bedrock cache-write rate omitted its TTL")
    if not rate.unit_price_per_million.is_finite() or rate.unit_price_per_million < 0:
        raise BedrockPriceListError("AWS Bedrock rate has an invalid unit price")


def _validate_snapshot(snapshot: BedrockPriceListSnapshot) -> None:
    if not is_exact_bedrock_source_version(snapshot.source_version):
        raise BedrockPriceListError("AWS Bedrock rate snapshot has invalid source provenance")
    if not snapshot.rates:
        raise BedrockPriceListError("AWS Bedrock rate snapshot is empty")
    seen: set[tuple[str, str, str, str, str, str | None]] = set()
    meters_by_route: dict[tuple[str, str, str, str], set[str]] = {}
    for rate in snapshot.rates:
        _validate_rate(rate)
        identity = (
            rate.model,
            rate.source_region,
            rate.routing_type,
            rate.service_tier,
            rate.meter,
            rate.cache_ttl,
        )
        if identity in seen:
            raise BedrockPriceListError("AWS Bedrock rate snapshot contains a duplicate exact rate")
        seen.add(identity)
        route = (rate.model, rate.source_region, rate.routing_type, rate.service_tier)
        meters_by_route.setdefault(route, set()).add(rate.meter)
    if any(meters != _REQUIRED_METERS for meters in meters_by_route.values()):
        raise BedrockPriceListError("AWS Bedrock rate snapshot contains an incomplete route")


def _meter_from_usage_type(usage_type: str) -> tuple[str, str | None] | None:
    lowered = usage_type.lower()
    if any(marker in lowered for marker in ("batch", "latencyoptimized", "provisioned", "reserved")):
        return None
    if "cachewrite" in lowered or "cache_write" in lowered:
        return "cache_write_input_tokens", "1h" if "1h" in lowered else "5m"
    if "cacheread" in lowered or "cache_read" in lowered:
        return "cached_input_tokens", None
    if "outputtoken" in lowered or "output_token" in lowered:
        return "output_tokens", None
    if "inputtoken" in lowered or "input_token" in lowered:
        return "input_tokens", None
    return None


def _term_price(payload: dict[str, Any], sku: str) -> Decimal:
    terms = payload.get("terms", {}).get("OnDemand", {}).get(sku)
    if not isinstance(terms, dict) or len(terms) != 1:
        raise BedrockPriceListError(f"AWS Price List SKU {sku!r} does not have one on-demand term")
    term = next(iter(terms.values()))
    dimensions = term.get("priceDimensions") if isinstance(term, dict) else None
    if not isinstance(dimensions, dict) or len(dimensions) != 1:
        raise BedrockPriceListError(f"AWS Price List SKU {sku!r} does not have one price dimension")
    dimension = next(iter(dimensions.values()))
    if dimension.get("unit") != "1M tokens":
        raise BedrockPriceListError(f"AWS Price List SKU {sku!r} changed token units")
    try:
        price = Decimal(dimension["pricePerUnit"]["USD"])
    except (InvalidOperation, KeyError, TypeError) as exc:
        raise BedrockPriceListError(f"AWS Price List SKU {sku!r} omitted an exact USD price") from exc
    if not price.is_finite() or price < 0:
        raise BedrockPriceListError(f"AWS Price List SKU {sku!r} has an invalid USD price")
    return price


def _extended_access_rates(pricing_page_html: str) -> tuple[BedrockImportedRate, ...]:
    parser = _VisibleTextParser()
    parser.feed(pricing_page_html)
    text = " ".join(parser.parts)
    match = re.search(
        r"Claude 3\.5 Sonnet v2\s+\(Public Extended Access, Effective 1 Dec 2025\)\s+"
        r"(?P<regions>.*?)\s+\$(?P<input>\d+(?:\.\d+)?)\s+\$(?P<output>\d+(?:\.\d+)?)\s+"
        r"\$(?:\d+(?:\.\d+)?)\s+\$(?:\d+(?:\.\d+)?)\s+"
        r"\$(?P<write>\d+(?:\.\d+)?)\s+\$(?P<read>\d+(?:\.\d+)?)",
        text,
    )
    if match is None:
        raise BedrockPriceListError("AWS Bedrock pricing page omitted the versioned Claude 3.5 Sonnet v2 rate row")
    region_labels = [label for label in _AWS_REGION_BY_PRICING_LABEL if label in match.group("regions")]
    if set(region_labels) != set(_AWS_REGION_BY_PRICING_LABEL):
        raise BedrockPriceListError("AWS Bedrock extended-access row changed its supported source regions")
    prices = {
        "input_tokens": Decimal(match.group("input")),
        "output_tokens": Decimal(match.group("output")),
        "cache_write_input_tokens": Decimal(match.group("write")),
        "cached_input_tokens": Decimal(match.group("read")),
    }
    return tuple(
        BedrockImportedRate(
            model=_EXTENDED_ACCESS_MODEL_ID,
            source_region=_AWS_REGION_BY_PRICING_LABEL[label],
            routing_type=routing_type,
            service_tier="default",
            meter=meter,
            cache_ttl="5m" if meter == "cache_write_input_tokens" else None,
            unit_price_per_million=price,
        )
        for label in sorted(region_labels)
        for routing_type in ("in_region", "geo")
        for meter, price in sorted(prices.items())
    )


def parse_bedrock_price_list(
    price_list_payload: dict[str, Any],
    *,
    pricing_page_html: str,
) -> BedrockPriceListSnapshot:
    """Normalize only complete, exact standard token quartets from AWS data."""
    publication_date = price_list_payload.get("publicationDate")
    products = price_list_payload.get("products")
    if not isinstance(publication_date, str) or not publication_date or not isinstance(products, dict):
        raise BedrockPriceListError("AWS Bedrock Price List payload is missing publication metadata or products")

    imported: list[BedrockImportedRate] = []
    for sku, product in products.items():
        attributes = product.get("attributes") if isinstance(product, dict) else None
        if not isinstance(attributes, dict):
            continue
        service_name = attributes.get("servicename")
        if not isinstance(service_name, str):
            continue
        model = _MODEL_ID_BY_AWS_SERVICE_NAME.get(service_name)
        if model is None or model == _EXTENDED_ACCESS_MODEL_ID:
            continue
        source_region = attributes.get("regionCode")
        usage_type = attributes.get("usagetype")
        if not isinstance(source_region, str) or not isinstance(usage_type, str):
            continue
        parsed_meter = _meter_from_usage_type(usage_type)
        if parsed_meter is None:
            continue
        meter, cache_ttl = parsed_meter
        routing_types = ("global",) if "global" in usage_type.lower() else ("in_region", "geo")
        price = _term_price(price_list_payload, sku)
        for routing_type in routing_types:
            imported.append(
                BedrockImportedRate(
                    model=model,
                    source_region=source_region,
                    routing_type=routing_type,
                    service_tier="default",
                    meter=meter,
                    cache_ttl=cache_ttl,
                    unit_price_per_million=price,
                )
            )

    imported.extend(_extended_access_rates(pricing_page_html))
    for rate in imported:
        _validate_rate(rate)

    by_route: dict[tuple[str, str, str, str], set[str]] = {}
    for rate in imported:
        key = (rate.model, rate.source_region, rate.routing_type, rate.service_tier)
        by_route.setdefault(key, set()).add(rate.meter)
    complete_routes = {key for key, meters in by_route.items() if meters == _REQUIRED_METERS}
    complete_rates = tuple(
        sorted(
            (
                rate
                for rate in imported
                if (rate.model, rate.source_region, rate.routing_type, rate.service_tier) in complete_routes
            ),
            key=lambda rate: (
                rate.model,
                rate.source_region,
                rate.routing_type,
                rate.service_tier,
                rate.meter,
                rate.cache_ttl or "",
            ),
        )
    )
    if not complete_rates:
        raise BedrockPriceListError("AWS Bedrock Price List produced no complete region-qualified token rate sets")
    semantic_payload = [rate.to_payload() for rate in complete_rates]
    digest = hashlib.sha256(json.dumps(semantic_payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return BedrockPriceListSnapshot(
        source_version=(
            f"AmazonBedrockFoundationModels@{publication_date};"
            f"pricing-page-extended-access@{_EXTENDED_ACCESS_EFFECTIVE_DATE};sha256:{digest[:24]}"
        ),
        rates=complete_rates,
    )


async def fetch_bedrock_price_list(client: httpx.AsyncClient) -> BedrockPriceListSnapshot:
    try:
        price_list_response = await client.get(AWS_BEDROCK_PRICE_LIST_URL)
        price_list_response.raise_for_status()
        pricing_page_response = await client.get(AWS_BEDROCK_PRICING_PAGE_URL)
        pricing_page_response.raise_for_status()
        payload = price_list_response.json(parse_float=Decimal)
    except (httpx.HTTPError, ValueError) as exc:
        raise BedrockPriceListError("AWS Bedrock pricing sources could not be fetched and parsed") from exc
    if not isinstance(payload, dict):
        raise BedrockPriceListError("AWS Bedrock Price List did not parse to an object")
    return parse_bedrock_price_list(payload, pricing_page_html=pricing_page_response.text)
