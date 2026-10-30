"""Request-sized chat reservations and bounded embedding/rerank reservations.

Chat admission is an estimate, not a promise that actual spend cannot exceed
the hold or cap. Settlement always records the entire actual charge.
"""

from collections.abc import Mapping
from dataclasses import replace
from decimal import ROUND_CEILING, Decimal
import re
from typing import Any

from framework.billing.attempt_price_snapshot import AttemptPriceSnapshot
from framework.budget.funder_authority import AuthorityUnavailable, usd_units


def price_request_reservation(
    snapshot: AttemptPriceSnapshot,
    *,
    context_window: int | None,
    request_params: Mapping[str, Any],
    input_tokens: int | None = None,
) -> AttemptPriceSnapshot:
    if snapshot.operation == "chat_completion":
        return estimate_token_reservation(snapshot, input_tokens=input_tokens, request_params=request_params)
    if snapshot.operation == "image_generation":
        # This estimate is valid only for the single, fixed output contract in
        # openai_image_service. It is an admission estimate, never a spend receipt.
        if (
            snapshot.provider != "openai"
            or snapshot.model_name != "openai/gpt-image-1.5"
            or request_params.get("model") != "gpt-image-1.5"
            or request_params.get("size") != "1024x1024"
            or request_params.get("quality") != "medium"
            or request_params.get("n") != 1
            or type(request_params.get("n")) is not int
            or not isinstance(request_params.get("prompt"), str)
            or not request_params["prompt"]
        ):
            raise AuthorityUnavailable("Unsupported image admission request")
        estimate = image_request_estimate(request_params)
        return estimate_token_reservation(
            snapshot, input_tokens=estimate["input_tokens"], request_params={"max_tokens": estimate["output_tokens"]}
        )
    if snapshot.operation == "rerank":
        if snapshot.provider != "cohere":
            raise AuthorityUnavailable("This rerank provider has no certified admission bound")
        return estimate_cohere_rerank_reservation(snapshot, request_params=request_params)
    if snapshot.operation != "embedding" or type(context_window) is not int or context_window <= 0:
        raise AuthorityUnavailable("This provider operation has no certified admission bound")
    inputs = request_params.get("input")
    if isinstance(inputs, str) and inputs:
        count = 1
    elif isinstance(inputs, list) and inputs:
        if all(type(token) is int and token >= 0 for token in inputs):
            count = 1
        elif all(isinstance(item, str) and item for item in inputs) or all(
            isinstance(item, list) and item and all(type(token) is int and token >= 0 for token in item)
            for item in inputs
        ):
            count = len(inputs)
        else:
            raise AuthorityUnavailable("Embedding admission requires a bounded input collection")
    else:
        raise AuthorityUnavailable("Embedding admission requires a bounded input collection")
    if not snapshot.rates or any(rate.meter != "input_tokens" or rate.unit != "token" for rate in snapshot.rates):
        raise AuthorityUnavailable("Embedding request contains an unsupported billable meter")
    rate = max(rate.unit_price / rate.unit_size for rate in snapshot.rates)
    ceiling = (rate * context_window * count).quantize(Decimal("0.00000001"), rounding=ROUND_CEILING)
    if ceiling <= 0:
        raise AuthorityUnavailable("Embedding admission requires a positive captured price ceiling")
    usd_units(ceiling)
    return replace(snapshot, conservative=True, ceiling_usd=ceiling)


def image_request_estimate(request_params: Mapping[str, Any]) -> dict[str, int]:
    # GPT Image 1.5 medium square output is 1056 image tokens. See the provider's
    # image-generation guide. Actual response usage always settles the full cost.
    prompt = request_params.get("prompt")
    if not isinstance(prompt, str) or not prompt:
        raise AuthorityUnavailable("Image admission requires a nonempty text prompt")
    return {"input_tokens": len(prompt.encode("utf-8")), "output_tokens": 1056}


def estimate_cohere_rerank_reservation(
    snapshot: AttemptPriceSnapshot, *, request_params: Mapping[str, Any]
) -> AttemptPriceSnapshot:
    """Bound Cohere search units, including automatic splitting of long documents.

    Cohere prices one search per 100 chunks of at most 500 query/document
    tokens (https://cohere.com/pricing). UTF-8 bytes conservatively bound text
    tokens; repeating the query in each chunk must also fit that allowance.
    A long query uses the conservative one-byte-per-chunk bound.
    This reserves a ceiling; settlement requires the provider's search units.
    """
    query, documents = request_params.get("query"), request_params.get("documents")
    if snapshot.provider != "cohere" or snapshot.operation != "rerank":
        raise AuthorityUnavailable("This rerank provider has no certified admission bound")
    if not isinstance(query, str) or not query or not isinstance(documents, list) or not 1 <= len(documents) <= 1000:
        raise AuthorityUnavailable("Rerank admission requires a query and a bounded document collection")
    if any(not isinstance(document, str) or not document for document in documents):
        raise AuthorityUnavailable("Rerank admission requires non-empty text documents")
    if not snapshot.rates or any(rate.meter != "search_queries" or rate.unit != "query" for rate in snapshot.rates):
        raise AuthorityUnavailable("Rerank request contains an unsupported billable meter")
    try:
        capacity = max(1, 500 - len(query.encode("utf-8")))
        chunks = sum(max(1, (len(document.encode("utf-8")) + capacity - 1) // capacity) for document in documents)
    except UnicodeError as exc:
        raise AuthorityUnavailable("Rerank admission requires valid UTF-8 text") from exc
    search_units = (chunks + 99) // 100
    rate = max(rate.unit_price / rate.unit_size for rate in snapshot.rates)
    ceiling = (rate * search_units).quantize(Decimal("0.00000001"), rounding=ROUND_CEILING)
    if ceiling <= 0:
        raise AuthorityUnavailable("Rerank admission requires a positive captured price ceiling")
    usd_units(ceiling)
    return replace(snapshot, conservative=True, ceiling_usd=ceiling)


def request_output_limit(request_params: Mapping[str, Any]) -> int:
    limits = [
        request_params[key]
        for key in ("max_tokens", "max_completion_tokens", "max_output_tokens")
        if key in request_params
    ]
    # Zero is an exact bound: Anthropic's ``max_tokens=0`` prefill-only cache warm generates no output.
    if not limits or any(type(value) is not int or value < 0 for value in limits) or len(set(limits)) != 1:
        raise AuthorityUnavailable("Admission requires one unambiguous non-negative provider output limit")
    return limits[0]


def estimate_token_reservation(
    snapshot: AttemptPriceSnapshot, *, input_tokens: int | None, request_params: Mapping[str, Any]
) -> AttemptPriceSnapshot:
    if snapshot.operation not in {"chat_completion", "image_generation"}:
        raise AuthorityUnavailable("This provider operation has no supported admission estimate")
    if type(input_tokens) is not int or input_tokens <= 0:
        raise AuthorityUnavailable("Admission requires a positive input token estimate")
    output_tokens = request_output_limit(request_params)
    if type(request_params.get("n", 1)) is not int or request_params.get("n", 1) != 1:
        raise AuthorityUnavailable("Multiple generated choices require a separate certified admission bound")
    tools = request_params.get("tools", [])
    if not isinstance(tools, list) or any(
        not isinstance(tool, Mapping) or tool.get("type") != "function" for tool in tools
    ):
        raise AuthorityUnavailable("Provider-native billable tools require a separate admission bound")
    tiers: list[tuple[int, str]] = []
    for rate in snapshot.rates:
        tier = rate.dimensions.get("long_context_tier")
        if tier is not None and tier != "standard":
            match = re.fullmatch(r"above_(\d+)_tokens", tier)
            if match is None:
                raise AuthorityUnavailable("Admission cannot resolve captured input pricing tier")
            if input_tokens > int(match.group(1)):
                tiers.append((int(match.group(1)), tier))
    selected_tier = max(tiers)[1] if tiers else "standard"
    rates: dict[str, tuple[int, Decimal]] = {}
    for rate in snapshot.rates:
        if rate.unit != "token" or rate.meter not in {
            "input_tokens",
            "output_tokens",
            "cached_input_tokens",
            "cache_write_input_tokens",
        }:
            raise AuthorityUnavailable("Attempt includes an unbounded billable meter")
        tier = rate.dimensions.get("long_context_tier")
        if tier is not None and tier != selected_tier:
            continue
        # Prefer an explicit tier over its unqualified base price. Cache prices
        # stay captured for settlement but do not inflate the input estimate.
        candidate = (len(rate.dimensions), rate.unit_price / rate.unit_size)
        existing = rates.get(rate.meter)
        if (
            existing is not None
            and existing[0] == candidate[0]
            and existing[1] != candidate[1]
            and rate.meter in {"input_tokens", "output_tokens"}
        ):
            raise AuthorityUnavailable("Admission requires unambiguous captured token prices")
        rates[rate.meter] = max(existing, candidate) if existing is not None else candidate
    if "input_tokens" not in rates or "output_tokens" not in rates:
        raise AuthorityUnavailable("Admission requires captured input and output prices")
    ceiling = (input_tokens * rates["input_tokens"][1] + output_tokens * rates["output_tokens"][1]).quantize(
        Decimal("0.00000001"), rounding=ROUND_CEILING
    )
    usd_units(ceiling)
    return replace(snapshot, conservative=False, ceiling_usd=ceiling)
