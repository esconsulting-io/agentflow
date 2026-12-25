"""Request-sized chat reservations and bounded embedding/rerank/TTS reservations.

Chat admission is an estimate, not a promise that actual spend cannot exceed
the hold or cap. Settlement always records the entire actual charge.
"""

from collections.abc import Mapping
from dataclasses import replace
from decimal import ROUND_CEILING, Decimal
from fractions import Fraction
from math import ceil
from typing import Any

from agentflow_core.budget.funder_authority import AuthorityUnavailable
from agentflow_core.budget.request_price_ceiling import estimate_chat_reservation, estimate_image_reservation
from agentflow_core.llm.image_generation import ImageGenerationOptions
from agentflow_core.llm.model_registry import get_model_spec, validate_image_generation_model_id
from agentflow_core.llm.providers.operation_bounds import operation_quantity_bound
from agentflow_core.usage_contracts.attempt_price_snapshot import AttemptPriceSnapshot
from agentflow_core.utils.usd import usd_units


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
