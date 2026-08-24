from decimal import Decimal
import json

import httpx
import pytest

from framework.billing.bedrock_price_list import (
    AWS_BEDROCK_PRICE_LIST_URL,
    AWS_BEDROCK_PRICING_PAGE_URL,
    BedrockPriceListError,
    BedrockPriceListSnapshot,
    fetch_bedrock_price_list,
    is_exact_bedrock_source_version,
    parse_bedrock_price_list,
)

_SONNET_4_SERVICE = "Claude Sonnet 4 (Amazon Bedrock Edition)"
_SONNET_4_MODEL = "bedrock/anthropic.claude-sonnet-4-20250514-v1:0"
_SONNET_35_V2_MODEL = "bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0"
_EXTENDED_ACCESS_HTML = """
<table><tr><td>Claude 3.5 Sonnet v2 (Public Extended Access, Effective 1 Dec 2025)</td>
<td>US East (N. Virginia), US East (Ohio), US West (Oregon)</td>
<td>$6.00</td><td>$30.00</td><td>$3.00</td><td>$15.00</td><td>$7.50</td><td>$0.60</td>
</tr></table>
"""


def _price_list_payload(*, include_global_output: bool = True):
    products = {}
    terms = {}

    def add(sku, service, usage_type, price):
        products[sku] = {
            "sku": sku,
            "attributes": {
                "servicename": service,
                "regionCode": "us-east-1",
                "usagetype": f"USE1-MP:USE1_{usage_type}-Units",
            },
        }
        terms[sku] = {
            f"{sku}.term": {
                "priceDimensions": {
                    f"{sku}.term.dimension": {
                        "unit": "1M tokens",
                        "pricePerUnit": {"USD": price},
                    }
                }
            }
        }

    add("s4-input", _SONNET_4_SERVICE, "InputTokenCount", "3")
    add("s4-output", _SONNET_4_SERVICE, "OutputTokenCount", "15")
    add("s4-read", _SONNET_4_SERVICE, "CacheReadInputTokenCount", "0.3")
    add("s4-write", _SONNET_4_SERVICE, "CacheWriteInputTokenCount", "3.75")
    add("s4-global-input", _SONNET_4_SERVICE, "InputTokenCount_Global", "2.7")
    if include_global_output:
        add("s4-global-output", _SONNET_4_SERVICE, "OutputTokenCount_Global", "13.5")
    add("s4-global-read", _SONNET_4_SERVICE, "CacheReadInputTokenCount_Global", "0.27")
    add("s4-global-write", _SONNET_4_SERVICE, "CacheWriteInputTokenCount_Global", "3.375")

    # The current Price List feed is stale for this public-extended-access
    # model. The importer must not let these rows overwrite AWS's controlling
    # service pricing page, which doubled rates effective 2025-12-01.
    stale_service = "Claude 3.5 Sonnet v2 (Amazon Bedrock Edition)"
    add("v2-input-stale", stale_service, "InputTokenCount", "3")
    add("v2-output-stale", stale_service, "OutputTokenCount", "15")
    add("v2-read-stale", stale_service, "CacheReadInputTokenCount", "0.3")
    add("v2-write-stale", stale_service, "CacheWriteInputTokenCount", "3.75")
    return {
        "publicationDate": "2026-08-14T09:45:46Z",
        "products": products,
        "terms": {"OnDemand": terms},
    }


def test_imports_region_and_routing_qualified_complete_rate_sets():
    snapshot = parse_bedrock_price_list(
        _price_list_payload(),
        pricing_page_html=_EXTENDED_ACCESS_HTML,
    )

    sonnet_4 = [rate for rate in snapshot.rates if rate.model == _SONNET_4_MODEL]
    assert {(rate.source_region, rate.routing_type) for rate in sonnet_4} == {
        ("us-east-1", "in_region"),
        ("us-east-1", "geo"),
        ("us-east-1", "global"),
    }
    assert {rate.meter for rate in sonnet_4 if rate.routing_type == "global"} == {
        "input_tokens",
        "output_tokens",
        "cached_input_tokens",
        "cache_write_input_tokens",
    }
    assert all(rate.cache_ttl == "5m" for rate in sonnet_4 if rate.meter == "cache_write_input_tokens")
    assert snapshot.source_version.startswith("AmazonBedrockFoundationModels@2026-08-14T09:45:46Z;")


def test_stale_price_list_rows_are_replaced_by_versioned_aws_service_page_rates():
    snapshot = parse_bedrock_price_list(
        _price_list_payload(),
        pricing_page_html=_EXTENDED_ACCESS_HTML,
    )
    v2_us_east_1 = {
        rate.meter: rate.unit_price_per_million
        for rate in snapshot.rates
        if rate.model == _SONNET_35_V2_MODEL and rate.source_region == "us-east-1" and rate.routing_type == "in_region"
    }

    assert v2_us_east_1 == {
        "input_tokens": Decimal("6.00"),
        "output_tokens": Decimal("30.00"),
        "cache_write_input_tokens": Decimal("7.50"),
        "cached_input_tokens": Decimal("0.60"),
    }
    assert "pricing-page-extended-access@2025-12-01" in snapshot.source_version


def test_incomplete_route_is_not_imported():
    snapshot = parse_bedrock_price_list(
        _price_list_payload(include_global_output=False),
        pricing_page_html=_EXTENDED_ACCESS_HTML,
    )

    assert not any(rate.model == _SONNET_4_MODEL and rate.routing_type == "global" for rate in snapshot.rates)


def test_missing_versioned_pricing_page_override_fails_closed():
    with pytest.raises(BedrockPriceListError, match="omitted the versioned Claude 3.5 Sonnet v2"):
        parse_bedrock_price_list(_price_list_payload(), pricing_page_html="<html>changed</html>")


def test_source_version_validator_accepts_only_importer_provenance():
    snapshot = parse_bedrock_price_list(
        _price_list_payload(),
        pricing_page_html=_EXTENDED_ACCESS_HTML,
    )

    assert is_exact_bedrock_source_version(snapshot.source_version) is True
    assert is_exact_bedrock_source_version("catalog:stale-global-rates") is False
    assert is_exact_bedrock_source_version(snapshot.source_version.replace("sha256:", "sha256:x")) is False


def test_imported_snapshot_rejects_incomplete_persisted_route():
    snapshot = parse_bedrock_price_list(
        _price_list_payload(),
        pricing_page_html=_EXTENDED_ACCESS_HTML,
    )
    incomplete_route = tuple(
        rate
        for rate in snapshot.rates
        if rate.model == _SONNET_4_MODEL
        and rate.source_region == "us-east-1"
        and rate.routing_type == "in_region"
        and rate.meter != "output_tokens"
    )

    with pytest.raises(BedrockPriceListError, match="incomplete route"):
        BedrockPriceListSnapshot(source_version=snapshot.source_version, rates=incomplete_route)


@pytest.mark.asyncio
async def test_fetch_reads_both_first_party_aws_sources() -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        if str(request.url) == AWS_BEDROCK_PRICE_LIST_URL:
            return httpx.Response(200, content=json.dumps(_price_list_payload()).encode(), request=request)
        return httpx.Response(200, text=_EXTENDED_ACCESS_HTML, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        snapshot = await fetch_bedrock_price_list(client)

    assert requested == [AWS_BEDROCK_PRICE_LIST_URL, AWS_BEDROCK_PRICING_PAGE_URL]
    assert is_exact_bedrock_source_version(snapshot.source_version)


@pytest.mark.asyncio
@pytest.mark.parametrize("failing_url", [AWS_BEDROCK_PRICE_LIST_URL, AWS_BEDROCK_PRICING_PAGE_URL])
async def test_fetch_fails_closed_when_either_aws_source_rejects(failing_url: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == failing_url:
            return httpx.Response(503, request=request)
        if str(request.url) == AWS_BEDROCK_PRICE_LIST_URL:
            return httpx.Response(200, json=_price_list_payload(), request=request)
        return httpx.Response(200, text=_EXTENDED_ACCESS_HTML, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(BedrockPriceListError, match="could not be fetched and parsed"):
            await fetch_bedrock_price_list(client)


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"not-json", b"[]"])
async def test_fetch_fails_closed_for_malformed_price_list_payload(body: bytes) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AWS_BEDROCK_PRICE_LIST_URL:
            return httpx.Response(200, content=body, request=request)
        return httpx.Response(200, text=_EXTENDED_ACCESS_HTML, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(BedrockPriceListError):
            await fetch_bedrock_price_list(client)
