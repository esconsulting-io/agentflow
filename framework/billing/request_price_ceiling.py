"""Request-sized chat reservations and bounded embedding/rerank/TTS reservations.

Chat admission is an estimate, not a promise that actual spend cannot exceed
the hold or cap. Settlement always records the entire actual charge.
"""

from collections.abc import Mapping, Sequence
from dataclasses import replace
from decimal import ROUND_CEILING, Decimal
from fractions import Fraction
from math import ceil
import re
from typing import Any

from framework.budget.funder_authority import AuthorityUnavailable
from framework.llm.image_generation import ImageGenerationOptions
from framework.llm.model_registry import get_model_spec, validate_image_generation_model_id
from framework.llm.providers.operation_bounds import operation_quantity_bound
from framework.usage_contracts.attempt_price_snapshot import AttemptPriceSnapshot
from framework.utils.usd import usd_units


def price_request_reservation(
    snapshot: AttemptPriceSnapshot,
    *,
    context_window: int | None,
    request_params: Mapping[str, Any],
    input_tokens: int | None = None,
) -> AttemptPriceSnapshot:
    if snapshot.operation == "decision":
        # The proprietary tokenizer is not certified locally. Reserve the full input
        # window per question, including providers that reprocess state for each head.
        if type(context_window) is not int or context_window <= 0 or not snapshot.rates:
            raise AuthorityUnavailable("Decision admission requires a reviewed context bound")
        questions = request_params.get("questions")
        if not isinstance(questions, Mapping) or not 1 <= len(questions) <= 64:
            raise AuthorityUnavailable("Decision admission requires bounded questions")
        if {rate.meter for rate in snapshot.rates} != {"input_tokens", "output_tokens"}:
            raise AuthorityUnavailable("Decision admission requires captured input and output prices")
        if any(
            rate.unit != "token"
            or rate.dimensions
            or rate.meter not in {"input_tokens", "output_tokens"}
            or (rate.meter == "output_tokens" and rate.unit_price != 0)
            for rate in snapshot.rates
        ):
            raise AuthorityUnavailable("Decision model has unsupported billable dimensions")
        rate = max(
            (rate.unit_price / rate.unit_size for rate in snapshot.rates if rate.meter == "input_tokens"),
        )
        ceiling = (rate * context_window * len(questions)).quantize(Decimal("0.00000001"), rounding=ROUND_CEILING)
        usd_units(ceiling)
        return replace(snapshot, conservative=True, ceiling_usd=ceiling)
    if snapshot.operation == "chat_completion":
        return estimate_chat_reservation(snapshot, input_tokens=input_tokens, request_params=request_params)
    if snapshot.operation == "image_generation":
        return estimate_image_reservation(snapshot, image_request_estimate(request_params))
    if snapshot.operation in {"tts", "rerank"}:
        bound = operation_quantity_bound(snapshot.provider, snapshot.model_name, snapshot.operation)
        quantity = bound.count(request_params)
        if not snapshot.rates or any(rate.meter != bound.meter or rate.unit != bound.unit for rate in snapshot.rates):
            raise AuthorityUnavailable(f"{snapshot.operation} request contains an unsupported billable meter")
        unit_price = max(rate.unit_price / rate.unit_size for rate in snapshot.rates)
        ceiling = (unit_price * quantity).quantize(Decimal("0.00000001"), rounding=ROUND_CEILING)
        if ceiling <= 0:
            raise AuthorityUnavailable(f"{snapshot.operation} admission requires a positive captured price ceiling")
        usd_units(ceiling)
        return replace(snapshot, conservative=True, ceiling_usd=ceiling)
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


def image_request_estimate(request_params: Mapping[str, Any]) -> dict[str, int]:
    model = request_params.get("model")
    if not isinstance(model, str):
        raise AuthorityUnavailable("Image admission requires an exact model ID")
    try:
        validate_image_generation_model_id(model)
        options = ImageGenerationOptions.model_validate(
            {key: request_params[key] for key in ImageGenerationOptions.model_fields if key in request_params}
        ).for_model(model)
    except (ValueError, TypeError, RuntimeError) as exc:
        raise AuthorityUnavailable("Unsupported image admission request") from exc
    prompt = request_params.get("prompt")
    if (
        not isinstance(prompt, str)
        or not prompt
        or type(request_params.get("n")) is not int
        or request_params["n"] != 1
    ):
        raise AuthorityUnavailable("Image admission requires one output and a nonempty text prompt")
    spec = get_model_spec(model)
    if spec is None:  # validate_image_generation_model_id accepted it, so the registry has it.
        raise RuntimeError(f"Image model {model!r} has no registry spec")
    if spec.provider == "openai":
        assert options.size is not None and options.quality is not None
        # GPT Image 2.6's published calculator: quality grid, half-even short edge, then area and quality scaling.
        # https://developers.openai.com/api/docs/guides/image-generation#calculating-costs
        width, height = (int(edge) for edge in options.size.split("x"))
        long_cells = {"low": 16, "medium": 24, "high": 48, "xhigh": 64, "max": 96}[options.quality]
        short_cells = round(Fraction(long_cells * min(width, height), max(width, height)))
        base_tokens = ceil(Fraction(long_cells * short_cells * (2_000_000 + width * height), 4_000_000))
        image_tokens = ceil(base_tokens * {"low": Fraction(42, 10), "medium": Fraction(33, 10)}.get(options.quality, 1))
        text_tokens = 0
    else:
        if options.size is None:  # for_model fills the model's default size.
            raise RuntimeError(f"Image model {model!r} resolved no size")
        image_tokens = {"1K": 1120, "2K": 1680, "4K": 2520}[options.size]
        text_tokens = spec.max_tokens  # Explicit output limit, including thinking.
    if text_tokens is None:
        raise AuthorityUnavailable("Image admission requires a captured output-token limit")
    return {
        "input_tokens": len(prompt.encode("utf-8")),
        "output_tokens": text_tokens,
        "output_image_tokens": image_tokens,
    }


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
