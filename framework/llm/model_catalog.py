"""Refreshable model-catalog overlay for the canonical model registry.

External sources feed validated numeric facts — per-1k pricing, long-context
tiers, context windows, max output tokens — that are overlaid onto the
code-owned registry via :func:`framework.llm.model_registry.set_spec_overrides`:

- LiteLLM raw map (primary): per-token USD rates and token limits.
- xAI first-party API (authoritative for ``xai/*`` models): prices in USD
  cents per 100 million tokens.
- models.dev (cross-check only, never applied): USD per 1M tokens.

Identity, display, and capability fields (name, description, reasoning
efforts, temperature bounds, vision) stay code-owned, and the model allowlist
is never modified. A snapshot that fails validation is discarded and the
previously applied snapshot (or the pure code registry) keeps serving.
"""

import asyncio
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from functools import cache
import os
import re
from typing import Any, NamedTuple

import httpx

from config import settings as config_settings
from framework.llm.model_registry import (
    ModelSpec,
    get_code_model_spec,
    get_model_spec,
    get_supported_model_ids,
    set_spec_overrides,
)
from framework.llm.provider_ids import OPENROUTER_PROVIDER_ID
from framework.llm.usage_helpers import model_cost_candidates
from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import safe_increment

logger = get_logger()

_LITELLM_MAP_URL = "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
_LITELLM_COMMITS_URL = "https://api.github.com/repos/BerriAI/litellm/commits"
_LITELLM_MAP_PATH = "model_prices_and_context_window.json"
_XAI_MODELS_URL = "https://api.x.ai/v1/language-models"
_OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
_MODELS_DEV_URL = "https://models.dev/api.json"

_FETCH_TIMEOUT_SECONDS = 30.0
_MIN_LITELLM_MAP_ENTRIES = 1000
_MIN_PRICED_MODEL_COVERAGE = 0.80
_MAX_RATE_CHANGE_FACTOR = 5.0
_CROSS_CHECK_DISAGREEMENT_RATIO = 0.10
# xAI prices are USD cents per 100M tokens; $/1k = value / 10_000_000.
_XAI_PRICE_DIVISOR = 10_000_000
# models.dev costs are USD per 1M tokens; $/1k = value / 1000.
_MODELS_DEV_PRICE_DIVISOR = 1000

_TIER_KEY_RE = re.compile(
    r"^(input_cost_per_token|output_cost_per_token|cache_read_input_token_cost"
    r"|cache_creation_input_token_cost)_above_(\d+)k_tokens$"
)
_SERVICE_TIER_KEY_SUFFIXES = {
    "batch": "batches",
    "flex": "flex",
    "priority": "priority",
}

_OVERLAY_FIELDS = (
    "cost_per_1k_tokens",
    "long_context_token_threshold",
    "long_context_cost_per_1k_tokens",
    "service_tier_cost_per_1k_tokens",
    "long_context_service_tier_cost_per_1k_tokens",
    "context_window",
    "max_tokens",
)

# Providers whose models bill Anthropic-style cache-creation premiums (1.25x
# input) — the cache_write rate must come from the map or the code registry,
# never be guessed from the input rate.
_ANTHROPIC_BILLED_PROVIDERS = frozenset({"anthropic", "bedrock"})


class ModelCatalogRefreshError(Exception):
    """A refresh attempt failed; the previously applied snapshot stays active."""


class ModelCatalogDisabledError(Exception):
    """Refresh requested while MODEL_CATALOG_AUTO_REFRESH is off."""


@dataclass(frozen=True)
class CatalogFacts:
    """Externally sourced numeric facts for one model.

    Base ``cost_per_1k_tokens`` rates are always present — a model without
    external input/output rates is simply not covered by the snapshot. For
    the remaining fields ``None`` means "no external value — inherit the
    code-registry value".
    """

    cost_per_1k_tokens: dict[str, float]
    long_context_token_threshold: int | None
    long_context_cost_per_1k_tokens: dict[str, float] | None
    service_tier_cost_per_1k_tokens: dict[str, dict[str, float]] | None
    long_context_service_tier_cost_per_1k_tokens: dict[str, dict[str, float]] | None
    context_window: int | None
    max_tokens: int | None


@dataclass(frozen=True)
class CatalogSnapshot:
    """One validated, applied catalog refresh."""

    snapshot_id: str
    fetched_at: str
    facts: dict[str, CatalogFacts]
    provenance: dict[str, str]
    # Non-blocking applied findings. The admin status API exposes this as
    # "warnings" for compatibility, but startup logs them at INFO.
    warnings: list[dict[str, Any]]
    rejected: list[dict[str, Any]]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _snapshot_age_seconds(fetched_at: str) -> float | None:
    try:
        fetched = datetime.fromisoformat(fetched_at.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None
    return max(0.0, (datetime.now(timezone.utc) - fetched).total_seconds())


# Per-1k USD rates round to 12 decimals: enough for any real rate (the
# smallest catalog rates are ~1e-08 per 1k) while flushing binary float noise
# from the per-token -> per-1k conversion that would otherwise register as
# drift against exact code-registry values.
_RATE_DECIMALS = 12


def _per_1k(value: Any) -> float | None:
    """Convert a per-token USD rate to per-1k; None for missing/non-numeric."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(float(value) * 1000.0, _RATE_DECIMALS)


def _decimal_per_1k(value: Any) -> float | None:
    """Convert OpenRouter string per-token USD rates to per-1k."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        rate = Decimal(text)
    except InvalidOperation:
        return None
    if rate < 0:
        return None
    return round(float(rate * Decimal(1000)), _RATE_DECIMALS)


def _xai_per_1k(value: Any) -> float | None:
    """Convert an xAI cents-per-100M-tokens price to USD per 1k tokens."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(float(value) / _XAI_PRICE_DIVISOR, _RATE_DECIMALS)


def _positive_int(value: Any) -> int | None:
    if type(value) is int:
        return value if value > 0 else None
    if isinstance(value, float) and value.is_integer() and value > 0:
        return int(value)
    if isinstance(value, bool):
        return None
    return None


# ---------------------------------------------------------------------------
# Source fetchers
# ---------------------------------------------------------------------------


async def _fetch_litellm_map(client: httpx.AsyncClient) -> tuple[dict[str, Any], str]:
    """Fetch the raw LiteLLM pricing map and a snapshot ref (sha/etag/timestamp)."""
    response = await client.get(_LITELLM_MAP_URL)
    response.raise_for_status()
    raw_map = response.json()
    if not isinstance(raw_map, dict):
        raise ModelCatalogRefreshError("LiteLLM model map did not parse to a JSON object")
    return raw_map, await _resolve_litellm_ref(client, response)


async def _resolve_litellm_ref(client: httpx.AsyncClient, map_response: httpx.Response) -> str:
    """Best-effort snapshot identifier: commit SHA, then ETag, then fetched-at time."""
    try:
        response = await client.get(
            _LITELLM_COMMITS_URL,
            params={"path": _LITELLM_MAP_PATH, "per_page": 1},
        )
        response.raise_for_status()
        commits = response.json()
        sha = commits[0]["sha"]
        if isinstance(sha, str) and sha:
            return sha[:12]
    except Exception as exc:  # noqa: BLE001 — ref lookup is best-effort; the map fetch already succeeded
        logger.info(
            f"LiteLLM commit SHA lookup failed; falling back to ETag: {exc}",
            event="model_catalog.ref_fallback",
        )
    etag = map_response.headers.get("etag", "").removeprefix("W/").strip('"').strip()
    return etag if etag else _utc_now_iso()


async def _fetch_xai_models(client: httpx.AsyncClient) -> list[dict[str, Any]] | None:
    """Fetch xAI first-party model facts; None when unconfigured or unavailable."""
    api_key = os.getenv("XAI_API_KEY")
    if not api_key:
        logger.info(
            "xAI catalog source skipped: XAI_API_KEY not configured",
            event="model_catalog.source_skipped",
            data={"source": "xai"},
        )
        return None
    try:
        response = await client.get(_XAI_MODELS_URL, headers={"Authorization": f"Bearer {api_key}"})
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:  # noqa: BLE001 — secondary source; litellm facts still apply
        logger.warning(
            f"xAI catalog fetch failed; xai/* models keep their LiteLLM/code facts: {exc}",
            event="model_catalog.source_error",
            data={"source": "xai"},
        )
        safe_increment("model_catalog.source_error", tags=["source:xai"])
        return None
    models = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(models, list):
        logger.warning(
            "xAI catalog response missing 'models' list; skipping source",
            event="model_catalog.source_error",
            data={"source": "xai"},
        )
        safe_increment("model_catalog.source_error", tags=["source:xai"])
        return None
    return [model for model in models if isinstance(model, dict)]


async def _fetch_openrouter_models(client: httpx.AsyncClient) -> dict[str, dict[str, Any]] | None:
    """Fetch OpenRouter model facts keyed by OpenRouter model id; None when unavailable."""
    headers: dict[str, str] = {"Accept": "application/json"}
    api_key = os.getenv("OPENROUTER_API_KEY")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        response = await client.get(_OPENROUTER_MODELS_URL, headers=headers)
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:  # noqa: BLE001 — optional source; code registry stays authoritative
        logger.warning(
            f"OpenRouter catalog fetch failed; openrouter/* models keep their code facts: {exc}",
            event="model_catalog.source_error",
            data={"source": "openrouter"},
        )
        safe_increment("model_catalog.source_error", tags=["source:openrouter"])
        return None
    models = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(models, list):
        logger.warning(
            "OpenRouter catalog response missing 'data' list; skipping source",
            event="model_catalog.source_error",
            data={"source": "openrouter"},
        )
        safe_increment("model_catalog.source_error", tags=["source:openrouter"])
        return None
    by_id: dict[str, dict[str, Any]] = {}
    for model in models:
        if not isinstance(model, dict):
            continue
        model_id = model.get("id")
        if isinstance(model_id, str) and model_id:
            by_id[model_id] = model
    return by_id


async def _fetch_models_dev(client: httpx.AsyncClient) -> dict[str, Any] | None:
    """Fetch the models.dev catalog (cross-check only); None when unavailable."""
    try:
        response = await client.get(_MODELS_DEV_URL)
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:  # noqa: BLE001 — warn-only source; refresh proceeds without the cross-check
        logger.warning(
            f"models.dev fetch failed; skipping pricing cross-check: {exc}",
            event="model_catalog.source_error",
            data={"source": "models_dev"},
        )
        safe_increment("model_catalog.source_error", tags=["source:models_dev"])
        return None
    return payload if isinstance(payload, dict) else None


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------


class _LitellmTier(NamedTuple):
    """Lowest ``*_above_<N>k_tokens`` pricing tier carrying input and output rates."""

    threshold_tokens: int
    input: float
    output: float
    cached: float | None
    cache_write: float | None


def _parse_litellm_tier(entry: dict[str, Any]) -> _LitellmTier | None:
    """Parse ``*_above_<N>k_tokens`` keys into the lowest complete pricing tier."""
    tiers: dict[int, dict[str, Any]] = {}
    for key, value in entry.items():
        match = _TIER_KEY_RE.match(key)
        if match is None:
            continue
        tiers.setdefault(int(match.group(2)) * 1000, {})[match.group(1)] = value
    for threshold in sorted(tiers):
        rates = tiers[threshold]
        tier_input = _per_1k(rates.get("input_cost_per_token"))
        tier_output = _per_1k(rates.get("output_cost_per_token"))
        if tier_input is None or tier_output is None:
            continue
        return _LitellmTier(
            threshold_tokens=threshold,
            input=tier_input,
            output=tier_output,
            cached=_per_1k(rates.get("cache_read_input_token_cost")),
            cache_write=_per_1k(rates.get("cache_creation_input_token_cost")),
        )
    return None


def _litellm_service_tier_rates(
    entry: dict[str, Any],
    code_spec: ModelSpec,
    *,
    base_rates: dict[str, float],
    key_suffix: str,
) -> dict[str, float] | None:
    """Parse one non-context service-tier rate table from LiteLLM map keys."""
    input_rate = _per_1k(entry.get(f"input_cost_per_token_{key_suffix}"))
    output_rate = _per_1k(entry.get(f"output_cost_per_token_{key_suffix}"))
    if input_rate is None or output_rate is None:
        return None

    cached_rate = _per_1k(entry.get(f"cache_read_input_token_cost_{key_suffix}"))
    if cached_rate is None:
        cached_rate = _derive_cached_rate_for_discounted_input(
            input_rate=input_rate,
            reference_rates=base_rates,
        )
    cache_write_rate = _per_1k(entry.get(f"cache_creation_input_token_cost_{key_suffix}"))
    if cache_write_rate is None:
        cache_write_rate = (
            base_rates["cache_write"] if code_spec.provider in _ANTHROPIC_BILLED_PROVIDERS else input_rate
        )
    return {
        "input": input_rate,
        "output": output_rate,
        "cached": cached_rate,
        "cache_write": cache_write_rate,
    }


def _derive_cached_rate_for_discounted_input(*, input_rate: float, reference_rates: dict[str, float]) -> float:
    reference_input = reference_rates.get("input") or 0.0
    if reference_input <= 0:
        return input_rate
    return input_rate * (reference_rates["cached"] / reference_input)


def _parse_litellm_service_tier(
    entry: dict[str, Any],
    *,
    key_suffix: str,
) -> _LitellmTier | None:
    """Parse ``*_above_<N>k_tokens_<tier>`` keys for one service tier."""
    tiers: dict[int, dict[str, Any]] = {}
    marker = f"k_tokens_{key_suffix}"
    for key, value in entry.items():
        if not key.endswith(marker):
            continue
        for rate_key in (
            "input_cost_per_token",
            "output_cost_per_token",
            "cache_read_input_token_cost",
            "cache_creation_input_token_cost",
        ):
            prefix = f"{rate_key}_above_"
            if not key.startswith(prefix):
                continue
            threshold_text = key.removeprefix(prefix).removesuffix(marker)
            if not threshold_text.isdigit():
                continue
            tiers.setdefault(int(threshold_text) * 1000, {})[rate_key] = value
    for threshold in sorted(tiers):
        rates = tiers[threshold]
        tier_input = _per_1k(rates.get("input_cost_per_token"))
        tier_output = _per_1k(rates.get("output_cost_per_token"))
        if tier_input is None or tier_output is None:
            continue
        return _LitellmTier(
            threshold_tokens=threshold,
            input=tier_input,
            output=tier_output,
            cached=_per_1k(rates.get("cache_read_input_token_cost")),
            cache_write=_per_1k(rates.get("cache_creation_input_token_cost")),
        )
    return None


def _litellm_service_tier_tables(
    entry: dict[str, Any],
    code_spec: ModelSpec,
    *,
    base_rates: dict[str, float],
    long_context_rates: dict[str, float] | None,
) -> tuple[dict[str, dict[str, float]] | None, dict[str, dict[str, float]] | None]:
    """Parse published service-tier pricing tables from LiteLLM metadata."""
    service_rates: dict[str, dict[str, float]] = {}
    long_service_rates: dict[str, dict[str, float]] = {}
    for service_tier, key_suffix in _SERVICE_TIER_KEY_SUFFIXES.items():
        rates = _litellm_service_tier_rates(
            entry,
            code_spec,
            base_rates=base_rates,
            key_suffix=key_suffix,
        )
        if rates is not None:
            service_rates[service_tier] = rates

        long_tier = _parse_litellm_service_tier(entry, key_suffix=key_suffix)
        if long_tier is None:
            continue
        tier_cached = long_tier.cached
        if tier_cached is None:
            tier_cached = _derive_cached_rate_for_discounted_input(
                input_rate=long_tier.input,
                reference_rates=long_context_rates if long_context_rates is not None else base_rates,
            )
        tier_cache_write = long_tier.cache_write
        if tier_cache_write is None:
            if code_spec.provider in _ANTHROPIC_BILLED_PROVIDERS:
                tier_cache_write = (
                    long_context_rates["cache_write"] if long_context_rates is not None else base_rates["cache_write"]
                )
            else:
                tier_cache_write = long_tier.input
        long_service_rates[service_tier] = {
            "input": long_tier.input,
            "output": long_tier.output,
            "cached": tier_cached,
            "cache_write": tier_cache_write,
        }
    return service_rates or None, long_service_rates or None


def _litellm_facts(canonical_id: str, code_spec: ModelSpec, raw_map: dict[str, Any]) -> CatalogFacts | None:
    """Normalize one model's LiteLLM entry into overlay facts.

    Returns None when the map doesn't cover the model (no entry, or missing
    input/output rates) — the model then keeps its code facts.
    """
    if canonical_id.startswith(f"{OPENROUTER_PROVIDER_ID}/"):
        return None

    entry: dict[str, Any] | None = None
    for candidate in model_cost_candidates(canonical_id):
        found = raw_map.get(candidate)
        if isinstance(found, dict):
            entry = found
            break
    if entry is None:
        return None

    input_rate = _per_1k(entry.get("input_cost_per_token"))
    output_rate = _per_1k(entry.get("output_cost_per_token"))
    if input_rate is None or output_rate is None:
        return None

    code_rates = code_spec.cost_per_1k_tokens
    if code_rates is None:
        return None

    cached_rate = _per_1k(entry.get("cache_read_input_token_cost"))
    if cached_rate is None:
        cached_rate = code_rates["cached"]
    cache_write_rate = _per_1k(entry.get("cache_creation_input_token_cost"))
    if cache_write_rate is None:
        # Anthropic (direct or via Bedrock) bills cache creation at a premium;
        # never guess it from the input rate. Other providers price cache
        # creation at the input rate.
        cache_write_rate = (
            code_rates["cache_write"] if code_spec.provider in _ANTHROPIC_BILLED_PROVIDERS else input_rate
        )

    threshold: int | None = None
    tier_rates: dict[str, float] | None = None
    tier = _parse_litellm_tier(entry)
    if tier is not None:
        threshold = tier.threshold_tokens
        code_tier = code_spec.long_context_cost_per_1k_tokens
        tier_cached = tier.cached
        if tier_cached is None:
            tier_cached = code_tier["cached"] if code_tier is not None else cached_rate
        tier_cache_write = tier.cache_write
        if tier_cache_write is None:
            if code_spec.provider in _ANTHROPIC_BILLED_PROVIDERS:
                tier_cache_write = code_tier["cache_write"] if code_tier is not None else code_rates["cache_write"]
            else:
                tier_cache_write = tier.input
        tier_rates = {
            "input": tier.input,
            "output": tier.output,
            "cached": tier_cached,
            "cache_write": tier_cache_write,
        }
    service_tier_rates, long_context_service_tier_rates = _litellm_service_tier_tables(
        entry,
        code_spec,
        base_rates={
            "input": input_rate,
            "output": output_rate,
            "cached": cached_rate,
            "cache_write": cache_write_rate,
        },
        long_context_rates=tier_rates,
    )

    return CatalogFacts(
        cost_per_1k_tokens={
            "input": input_rate,
            "output": output_rate,
            "cached": cached_rate,
            "cache_write": cache_write_rate,
        },
        long_context_token_threshold=threshold,
        long_context_cost_per_1k_tokens=tier_rates,
        service_tier_cost_per_1k_tokens=service_tier_rates,
        long_context_service_tier_cost_per_1k_tokens=long_context_service_tier_rates,
        context_window=_positive_int(entry.get("max_input_tokens")),
        max_tokens=_positive_int(entry.get("max_output_tokens")),
    )


def _openrouter_facts(
    canonical_id: str,
    code_spec: ModelSpec,
    openrouter_models: dict[str, dict[str, Any]],
) -> CatalogFacts | None:
    if not canonical_id.startswith("openrouter/"):
        return None
    openrouter_model_id = canonical_id.split("/", 1)[1]
    entry = openrouter_models.get(openrouter_model_id)
    if entry is None:
        return None
    pricing = entry.get("pricing")
    if not isinstance(pricing, dict):
        return None
    input_rate = _decimal_per_1k(pricing.get("prompt"))
    output_rate = _decimal_per_1k(pricing.get("completion"))
    if input_rate is None or output_rate is None:
        return None
    cached_rate = _decimal_per_1k(pricing.get("input_cache_read"))
    if cached_rate is None:
        cached_rate = input_rate
    cache_write_rate = _decimal_per_1k(pricing.get("input_cache_write"))
    if cache_write_rate is None:
        cache_write_rate = input_rate
    top_provider = entry.get("top_provider")
    if not isinstance(top_provider, dict):
        top_provider = {}
    context_window = _positive_int(entry.get("context_length")) or _positive_int(top_provider.get("context_length"))
    max_tokens = _positive_int(top_provider.get("max_completion_tokens"))
    if max_tokens is None:
        max_tokens = code_spec.max_tokens
    return CatalogFacts(
        cost_per_1k_tokens={
            "input": input_rate,
            "output": output_rate,
            "cached": cached_rate,
            "cache_write": cache_write_rate,
        },
        long_context_token_threshold=None,
        long_context_cost_per_1k_tokens=None,
        service_tier_cost_per_1k_tokens=None,
        long_context_service_tier_cost_per_1k_tokens=None,
        context_window=context_window,
        max_tokens=max_tokens,
    )


def _find_xai_entry(canonical_id: str, xai_models: list[dict[str, Any]]) -> dict[str, Any] | None:
    bare_id = canonical_id.split("/", 1)[1]
    for model in xai_models:
        aliases = model.get("aliases")
        if model.get("id") == bare_id or (isinstance(aliases, list) and bare_id in aliases):
            return model
    return None


def _merge_xai_facts(
    code_spec: ModelSpec,
    facts: CatalogFacts | None,
    entry: dict[str, Any],
) -> CatalogFacts | None:
    """Overlay xAI first-party values field-by-field onto LiteLLM-derived facts.

    When LiteLLM didn't cover the model, xAI alone can supply the facts as long
    as it provides both base input and output rates. xAI cache creation is
    auto, priced at the input rate (the convention documented in pricing.py).

    Returns ``facts`` itself (same object) when the entry carries nothing
    usable — the caller distinguishes "xai applied" by object identity.
    """
    input_rate = _xai_per_1k(entry.get("prompt_text_token_price"))
    output_rate = _xai_per_1k(entry.get("completion_text_token_price"))
    cached_rate = _xai_per_1k(entry.get("cached_prompt_text_token_price"))
    if input_rate is None and output_rate is None and cached_rate is None:
        return facts

    if facts is None:
        if input_rate is None or output_rate is None:
            return facts
        if cached_rate is None:
            code_rates = code_spec.cost_per_1k_tokens
            if code_rates is None:
                return facts
            cached_rate = code_rates["cached"]
        merged = CatalogFacts(
            cost_per_1k_tokens={
                "input": input_rate,
                "output": output_rate,
                "cached": cached_rate,
                "cache_write": input_rate,
            },
            long_context_token_threshold=None,
            long_context_cost_per_1k_tokens=None,
            service_tier_cost_per_1k_tokens=None,
            long_context_service_tier_cost_per_1k_tokens=None,
            context_window=None,
            max_tokens=None,
        )
    else:
        rates = dict(facts.cost_per_1k_tokens)
        if input_rate is not None:
            rates["input"] = input_rate
            rates["cache_write"] = input_rate
        if output_rate is not None:
            rates["output"] = output_rate
        if cached_rate is not None:
            rates["cached"] = cached_rate
        merged = replace(facts, cost_per_1k_tokens=rates)

    threshold = _positive_int(entry.get("long_context_threshold"))
    tier_input = _xai_per_1k(entry.get("prompt_text_token_price_long_context"))
    tier_output = _xai_per_1k(entry.get("completion_text_token_price_long_context"))
    if threshold is not None and tier_input is not None and tier_output is not None:
        merged = replace(
            merged,
            long_context_token_threshold=threshold,
            long_context_cost_per_1k_tokens={
                "input": tier_input,
                "output": tier_output,
                "cached": merged.cost_per_1k_tokens["cached"],
                "cache_write": tier_input,
            },
        )
    return merged


def _models_dev_rates(canonical_id: str, code_spec: ModelSpec, models_dev: dict[str, Any]) -> dict[str, float]:
    """Per-1k input/output reference rates from models.dev; empty when absent."""
    litellm_prefix, bare_id = canonical_id.split("/", 1)
    for provider_key in dict.fromkeys((litellm_prefix, code_spec.provider)):
        provider_entry = models_dev.get(provider_key)
        if not isinstance(provider_entry, dict):
            continue
        models = provider_entry.get("models")
        if not isinstance(models, dict):
            continue
        model_entry = models.get(bare_id)
        if not isinstance(model_entry, dict):
            continue
        cost = model_entry.get("cost")
        if not isinstance(cost, dict):
            continue
        rates: dict[str, float] = {}
        for key in ("input", "output"):
            value = cost.get(key)
            if not isinstance(value, bool) and isinstance(value, (int, float)):
                rates[key] = round(float(value) / _MODELS_DEV_PRICE_DIVISOR, _RATE_DECIMALS)
        return rates
    return {}


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _finding(model: str, field: str, kind: str, code_value: Any, applied_value: Any) -> dict[str, Any]:
    return {"model": model, "field": field, "kind": kind, "code_value": code_value, "applied_value": applied_value}


def _rate_change_out_of_bounds(current: float | None, new: float) -> bool:
    """True when a rate moves more than the allowed factor vs the current rate.

    A currently-zero rate jumping to any positive value is an unbounded
    increase (the over-billing direction), so it is out of bounds too. A new
    rate of zero is handled by the dedicated zero-rate check.
    """
    if current is None or new == 0:
        return False
    if current == 0:
        return new > 0
    return max(new / current, current / new) > _MAX_RATE_CHANGE_FACTOR


def _validate_model_facts(
    canonical_id: str,
    code_spec: ModelSpec,
    effective_spec: ModelSpec,
    facts: CatalogFacts,
) -> dict[str, Any] | None:
    """Return a rejection finding for out-of-bounds facts, or None when valid.

    Comparisons run against the *currently effective* rates (active overlay if
    present, else code) so a bad upstream value can't ratchet in via repeated
    refreshes against a stale baseline.
    """
    new_tier_rates = facts.long_context_cost_per_1k_tokens
    rate_tables: list[tuple[str, dict[str, float]]] = [("cost_per_1k_tokens", facts.cost_per_1k_tokens)]
    if new_tier_rates is not None:
        rate_tables.append(("long_context_cost_per_1k_tokens", new_tier_rates))
    for service_tier, rates in (facts.service_tier_cost_per_1k_tokens or {}).items():
        rate_tables.append((f"service_tier_cost_per_1k_tokens.{service_tier}", rates))
    for service_tier, rates in (facts.long_context_service_tier_cost_per_1k_tokens or {}).items():
        rate_tables.append((f"long_context_service_tier_cost_per_1k_tokens.{service_tier}", rates))
    for table_name, table in rate_tables:
        for key, value in table.items():
            if value < 0:
                return _finding(canonical_id, f"{table_name}.{key}", "negative_rate", None, value)

    def _zero_rate_finding(
        table_name: str,
        new_table: dict[str, float],
        current_table: dict[str, float],
    ) -> dict[str, Any] | None:
        for key, value in new_table.items():
            current = current_table.get(key, 0)
            if value == 0 and current > 0:
                return _finding(canonical_id, f"{table_name}.{key}", "zero_rate", current, 0)
        return None

    code_rates = code_spec.cost_per_1k_tokens or {}
    new_rates = facts.cost_per_1k_tokens
    if finding := _zero_rate_finding("cost_per_1k_tokens", new_rates, code_rates):
        return finding

    effective_rates = effective_spec.cost_per_1k_tokens or {}
    for key in ("input", "output"):
        current = effective_rates.get(key)
        if _rate_change_out_of_bounds(current, new_rates[key]):
            return _finding(
                canonical_id, f"cost_per_1k_tokens.{key}", "rate_change_exceeds_bounds", current, new_rates[key]
            )

    effective_service_rates = effective_spec.service_tier_cost_per_1k_tokens or {}
    for service_tier, rates in (facts.service_tier_cost_per_1k_tokens or {}).items():
        current_rates = effective_service_rates.get(service_tier, effective_rates)
        if finding := _zero_rate_finding(f"service_tier_cost_per_1k_tokens.{service_tier}", rates, current_rates):
            return finding
        for key in ("input", "output"):
            current = current_rates.get(key)
            if _rate_change_out_of_bounds(current, rates[key]):
                return _finding(
                    canonical_id,
                    f"service_tier_cost_per_1k_tokens.{service_tier}.{key}",
                    "rate_change_exceeds_bounds",
                    current,
                    rates[key],
                )

    effective_tier_rates = effective_spec.long_context_cost_per_1k_tokens
    if new_tier_rates is not None and effective_tier_rates is not None:
        for key in ("input", "output"):
            current = effective_tier_rates.get(key)
            if _rate_change_out_of_bounds(current, new_tier_rates[key]):
                return _finding(
                    canonical_id,
                    f"long_context_cost_per_1k_tokens.{key}",
                    "rate_change_exceeds_bounds",
                    current,
                    new_tier_rates[key],
                )
    effective_long_service_rates = effective_spec.long_context_service_tier_cost_per_1k_tokens or {}
    for service_tier, rates in (facts.long_context_service_tier_cost_per_1k_tokens or {}).items():
        current_rates = effective_long_service_rates.get(service_tier, effective_tier_rates or effective_rates)
        if finding := _zero_rate_finding(
            f"long_context_service_tier_cost_per_1k_tokens.{service_tier}",
            rates,
            current_rates,
        ):
            return finding
        for key in ("input", "output"):
            current = current_rates.get(key)
            if _rate_change_out_of_bounds(current, rates[key]):
                return _finding(
                    canonical_id,
                    f"long_context_service_tier_cost_per_1k_tokens.{service_tier}.{key}",
                    "rate_change_exceeds_bounds",
                    current,
                    rates[key],
                )
    return None


def _collect_model_warnings(
    canonical_id: str,
    facts: CatalogFacts,
    reference_rates: dict[str, float],
) -> list[dict[str, Any]]:
    """Non-blocking applied findings for source disagreements.

    Accepted LiteLLM limit reductions are intentionally quiet: the dynamic catalog
    owns mutable token limits, so lower applied limits should not re-emit
    recurring ``limit_shrunk`` warning logs or metrics after provider updates.
    """
    warnings: list[dict[str, Any]] = []

    applied_rates = facts.cost_per_1k_tokens
    for key in ("input", "output"):
        reference = reference_rates.get(key)
        applied = applied_rates[key]
        if not reference or not applied:
            continue
        if abs(applied - reference) / reference > _CROSS_CHECK_DISAGREEMENT_RATIO:
            warnings.append(
                _finding(canonical_id, f"cost_per_1k_tokens.{key}", "models_dev_disagreement", reference, applied)
            )
    return warnings


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class ModelCatalogService:
    """Holds the active/previous catalog snapshots and applies the overlay."""

    def __init__(self) -> None:
        self._active: CatalogSnapshot | None = None
        self._previous: CatalogSnapshot | None = None
        self._refresh_lock = asyncio.Lock()

    @property
    def active_snapshot_id(self) -> str | None:
        return self._active.snapshot_id if self._active is not None else None

    async def refresh(self) -> CatalogSnapshot:
        """Fetch, normalize, validate, and apply a new catalog snapshot.

        Raises:
            ModelCatalogDisabledError: When MODEL_CATALOG_AUTO_REFRESH is off.
            ModelCatalogRefreshError: When the primary fetch or snapshot-level
                validation fails; the previously applied snapshot stays active.
        """
        if not config_settings.MODEL_CATALOG_AUTO_REFRESH:
            raise ModelCatalogDisabledError("Model catalog auto-refresh is disabled (MODEL_CATALOG_AUTO_REFRESH)")
        async with self._refresh_lock:
            try:
                snapshot = await self._build_snapshot()
            except ModelCatalogRefreshError as exc:
                safe_increment("model_catalog.refresh", tags=["outcome:failed"])
                logger.warning(
                    f"Model catalog refresh failed; keeping active snapshot {self.active_snapshot_id!r}: {exc}",
                    event="model_catalog.refresh_failed",
                    data={"active_snapshot_id": self.active_snapshot_id},
                )
                raise
            self._previous = self._active
            self._active = snapshot
            overridden = self._apply(snapshot)
            non_blocking_findings = len(snapshot.warnings)
            safe_increment("model_catalog.refresh", tags=["outcome:success"])
            logger.info(
                f"Model catalog refreshed: snapshot {snapshot.snapshot_id} "
                f"({len(snapshot.facts)} models covered, {overridden} overridden, "
                f"{len(snapshot.rejected)} rejected, {non_blocking_findings} non-blocking findings)",
                event="model_catalog.refreshed",
                data={
                    "snapshot_id": snapshot.snapshot_id,
                    "covered": len(snapshot.facts),
                    "overridden": overridden,
                    "rejected": len(snapshot.rejected),
                    "warnings": non_blocking_findings,
                    "non_blocking_findings": non_blocking_findings,
                },
            )
            return snapshot

    def rollback(self) -> bool:
        """Swap the active and previous snapshots and re-apply. False if no previous."""
        if self._previous is None:
            return False
        self._active, self._previous = self._previous, self._active
        self._apply(self._active)
        safe_increment("model_catalog.rollback")
        logger.warning(
            f"Model catalog rolled back to snapshot {self._active.snapshot_id}",
            event="model_catalog.rollback",
            data={"snapshot_id": self._active.snapshot_id},
        )
        return True

    def clear(self) -> None:
        """Drop all snapshots and remove the overlay (tests / kill-switch path)."""
        from framework.llm.model_registry import clear_spec_overrides

        self._active = None
        self._previous = None
        clear_spec_overrides()

    def status(self) -> dict[str, Any]:
        """Snapshot status plus per-field drift of effective specs vs the code registry."""
        active = self._active
        snapshot_age_seconds = _snapshot_age_seconds(active.fetched_at) if active is not None else None
        refresh_interval = config_settings.MODEL_CATALOG_REFRESH_INTERVAL_SECONDS
        snapshot_stale = active is not None and (
            snapshot_age_seconds is None or snapshot_age_seconds > refresh_interval * 2
        )
        drift: list[dict[str, Any]] = []
        if active is not None:
            for canonical_id in get_supported_model_ids():
                code_spec = get_code_model_spec(canonical_id)
                effective_spec = get_model_spec(canonical_id)
                if effective_spec is None or effective_spec is code_spec:
                    continue
                for field in _OVERLAY_FIELDS:
                    code_value = getattr(code_spec, field)
                    effective_value = getattr(effective_spec, field)
                    if effective_value != code_value:
                        drift.append(
                            {
                                "model": canonical_id,
                                "field": field,
                                "code_value": code_value,
                                "effective_value": effective_value,
                                "provenance": active.provenance.get(canonical_id, "code"),
                            }
                        )
        return {
            "auto_refresh_enabled": bool(config_settings.MODEL_CATALOG_AUTO_REFRESH),
            "snapshot_active": active is not None,
            "snapshot_id": active.snapshot_id if active is not None else None,
            "fetched_at": active.fetched_at if active is not None else None,
            "snapshot_age_seconds": snapshot_age_seconds,
            "snapshot_stale": snapshot_stale,
            "refresh_interval_seconds": refresh_interval,
            "applied_count": len(active.facts) if active is not None else 0,
            "rollback_available": self._previous is not None,
            "warnings": list(active.warnings) if active is not None else [],
            "rejected": list(active.rejected) if active is not None else [],
            "drift": drift,
        }

    async def _build_snapshot(self) -> CatalogSnapshot:
        fetched_at = _utc_now_iso()
        # follow_redirects stays False (httpx default, made explicit): a catalog
        # source must never silently redirect fetches to another host — a 3xx
        # fails the refresh and the previous snapshot stays active.
        async with httpx.AsyncClient(timeout=_FETCH_TIMEOUT_SECONDS, follow_redirects=False) as client:
            try:
                raw_map, ref = await _fetch_litellm_map(client)
            except ModelCatalogRefreshError:
                raise
            except Exception as exc:
                raise ModelCatalogRefreshError(f"LiteLLM map fetch failed: {exc}") from exc
            if len(raw_map) < _MIN_LITELLM_MAP_ENTRIES:
                raise ModelCatalogRefreshError(
                    f"LiteLLM map has {len(raw_map)} entries; expected at least {_MIN_LITELLM_MAP_ENTRIES}"
                )
            xai_models = await _fetch_xai_models(client)
            openrouter_models = await _fetch_openrouter_models(client)
            models_dev = await _fetch_models_dev(client)

        canonical_ids = get_supported_model_ids()
        normalized: dict[str, CatalogFacts] = {}
        provenance: dict[str, str] = dict.fromkeys(canonical_ids, "code")
        for canonical_id in canonical_ids:
            code_spec = get_code_model_spec(canonical_id)
            facts = _litellm_facts(canonical_id, code_spec, raw_map)
            source = "litellm" if facts is not None else "code"
            if xai_models is not None and canonical_id.startswith("xai/"):
                xai_entry = _find_xai_entry(canonical_id, xai_models)
                if xai_entry is not None:
                    merged = _merge_xai_facts(code_spec, facts, xai_entry)
                    if merged is not None and merged is not facts:
                        facts = merged
                        source = "xai"
            if openrouter_models is not None and canonical_id.startswith("openrouter/"):
                openrouter_facts = _openrouter_facts(canonical_id, code_spec, openrouter_models)
                if openrouter_facts is not None:
                    facts = openrouter_facts
                    source = "openrouter"
            if facts is None:
                continue
            normalized[canonical_id] = facts
            provenance[canonical_id] = source

        priced_ids = [
            cid
            for cid in canonical_ids
            if get_code_model_spec(cid).cost_per_1k_tokens is not None and not cid.startswith("openrouter/")
        ]
        if priced_ids:
            coverage = sum(1 for cid in priced_ids if cid in normalized) / len(priced_ids)
            if coverage < _MIN_PRICED_MODEL_COVERAGE:
                raise ModelCatalogRefreshError(
                    f"Catalog covers {coverage:.0%} of priced allowlisted models; "
                    f"expected at least {_MIN_PRICED_MODEL_COVERAGE:.0%}"
                )

        warnings: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        final_facts: dict[str, CatalogFacts] = {}
        final_provenance = dict(provenance)
        for canonical_id, facts in normalized.items():
            code_spec = get_code_model_spec(canonical_id)
            effective_spec = get_model_spec(canonical_id)
            if effective_spec is None:
                effective_spec = code_spec
            rejection = _validate_model_facts(canonical_id, code_spec, effective_spec, facts)
            if rejection is not None:
                rejected.append(rejection)
                safe_increment("model_catalog.model_rejected", tags=[f"kind:{rejection['kind']}"])
                logger.warning(
                    f"Model catalog rejected new facts for {canonical_id} "
                    f"({rejection['kind']} on {rejection['field']}); keeping currently effective facts",
                    event="model_catalog.model_rejected",
                    data=rejection,
                )
                prior_facts = self._active.facts.get(canonical_id) if self._active is not None else None
                if prior_facts is not None and self._active is not None:
                    final_facts[canonical_id] = prior_facts
                    final_provenance[canonical_id] = self._active.provenance.get(canonical_id, "code")
                else:
                    final_provenance[canonical_id] = "code"
                continue
            reference_rates = _models_dev_rates(canonical_id, code_spec, models_dev) if models_dev is not None else {}
            model_warnings = _collect_model_warnings(canonical_id, facts, reference_rates)
            for warning in model_warnings:
                safe_increment("model_catalog.warning", tags=[f"kind:{warning['kind']}"])
                logger.info(
                    f"Model catalog non-blocking finding for {canonical_id}: {warning['kind']} on {warning['field']} "
                    f"(reference {warning['code_value']!r}, applied {warning['applied_value']!r})",
                    event="model_catalog.non_blocking_finding",
                    data=warning,
                )
            warnings.extend(model_warnings)
            final_facts[canonical_id] = facts

        return CatalogSnapshot(
            snapshot_id=f"litellm:{ref}",
            fetched_at=fetched_at,
            facts=final_facts,
            provenance=final_provenance,
            warnings=warnings,
            rejected=rejected,
        )

    def _apply(self, snapshot: CatalogSnapshot) -> int:
        """Build full overlaid ModelSpecs once and install them. Returns override count."""
        overrides: dict[str, ModelSpec] = {}
        for canonical_id, facts in snapshot.facts.items():
            code_spec = get_code_model_spec(canonical_id)
            changed = {
                field: getattr(facts, field)
                for field in _OVERLAY_FIELDS
                if getattr(facts, field) is not None and getattr(facts, field) != getattr(code_spec, field)
            }
            if changed:
                overrides[canonical_id] = replace(code_spec, **changed)
        set_spec_overrides(overrides, snapshot_id=snapshot.snapshot_id)
        return len(overrides)


@cache
def get_model_catalog_service() -> ModelCatalogService:
    """Return the shared per-process ModelCatalogService singleton."""
    return ModelCatalogService()
