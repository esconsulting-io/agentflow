"""Recompute budget reservations from captured quantities and prices."""

from collections.abc import Mapping, Sequence
from dataclasses import replace
from decimal import ROUND_CEILING, Decimal
import re
from typing import Any

from agentflow_core.budget.funder_authority import AuthorityUnavailable
from agentflow_core.usage_contracts.attempt_price_snapshot import AttemptPriceSnapshot
from agentflow_core.utils.usd import usd_units


def estimate_image_reservation(snapshot: AttemptPriceSnapshot, quantities: Mapping[str, Any]) -> AttemptPriceSnapshot:
    """Price captured image/text token estimates; actual usage settles independently."""
    meters = {"input_tokens", "output_tokens", "output_image_tokens"}
    if snapshot.operation != "image_generation" or set(quantities) != meters:
        raise AuthorityUnavailable("Image admission requires exact token estimate inputs")
    if any(type(value) is not int or value < 0 for value in quantities.values()):
        raise AuthorityUnavailable("Image token estimates must be nonnegative integers")
    if {rate.meter for rate in snapshot.rates} != meters or any(
        rate.unit != "token" or rate.dimensions for rate in snapshot.rates
    ):
        raise AuthorityUnavailable("Image admission requires captured prices for its token meters")
    ceiling = sum(
        (Decimal(quantities[rate.meter]) * rate.unit_price / rate.unit_size for rate in snapshot.rates), Decimal(0)
    )
    ceiling = ceiling.quantize(Decimal("0.00000001"), rounding=ROUND_CEILING)
    usd_units(ceiling)
    return replace(snapshot, conservative=False, ceiling_usd=ceiling)


def estimate_provider_batch_reservation(
    snapshot: AttemptPriceSnapshot, *, item_input_tokens: Sequence[int], output_tokens: int
) -> AttemptPriceSnapshot:
    """Reserve a native provider batch as the sum of its items' chat estimates.

    A provider batch is one paid exit that runs every item as its own chat
    request under the single output limit the batch sends, so each item is
    sized exactly as an interactive chat request would be.
    """
    if isinstance(item_input_tokens, (str, bytes)) or not isinstance(item_input_tokens, Sequence):
        raise AuthorityUnavailable("Provider batch admission requires counted items")
    if not item_input_tokens:
        raise AuthorityUnavailable("Provider batch admission requires at least one counted item")
    ceiling = sum(
        (
            estimate_chat_reservation(
                snapshot, input_tokens=input_tokens, request_params={"max_tokens": output_tokens}
            ).ceiling_usd
            for input_tokens in item_input_tokens
        ),
        start=Decimal(0),
    )
    usd_units(ceiling)
    return replace(snapshot, conservative=False, ceiling_usd=ceiling)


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


def estimate_chat_reservation(
    snapshot: AttemptPriceSnapshot, *, input_tokens: int | None, request_params: Mapping[str, Any]
) -> AttemptPriceSnapshot:
    if snapshot.operation != "chat_completion":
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
        # Prefer an explicit tier over its unqualified base price.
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
    # Every input token may be billed as a cache write (a 1h Anthropic write is
    # 2x input), so bound input at the priciest input-side meter captured.
    input_price = max(
        price
        for meter, (_, price) in rates.items()
        if meter in {"input_tokens", "cached_input_tokens", "cache_write_input_tokens"}
    )
    ceiling = (input_tokens * input_price + output_tokens * rates["output_tokens"][1]).quantize(
        Decimal("0.00000001"), rounding=ROUND_CEILING
    )
    usd_units(ceiling)
    return replace(snapshot, conservative=False, ceiling_usd=ceiling)
