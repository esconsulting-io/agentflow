"""Refreshable model-catalog overlay for the canonical model registry.

External sources feed validated numeric facts — per-1k pricing, long-context
tiers, context windows, max output tokens — that are overlaid onto the
code-owned registry. LiteLLM deprecation dates also remove sunset models from
the AgentFlow catalog. The same refresh retains provider-specific discoveries
for credential-scoped BYO without changing the code-owned platform defaults:

- LiteLLM raw map (primary): per-token USD rates and token limits.
- xAI first-party API (authoritative for ``xai/*`` models): prices in USD
  cents per 100 million tokens.
- OpenRouter API: route catalog, modalities, supported params, and rates.
- models.dev (cross-check only, never applied): USD per 1M tokens.

For code-owned models, identity/display/capability fields stay code-owned and
only validated facts are overlaid. Newly discovered LiteLLM models become
eligible from the same live set after passing the AgentFlow runtime contract;
they do not need a code release or static registry entry. A snapshot that fails
validation is discarded and the previous snapshot is retained for diagnostics,
but catalog endpoints are gated until a successful live refresh verifies the
model set. Before the first successful live or persisted snapshot, catalog
endpoints stay empty rather than exposing an unverified static model list.
"""

import asyncio
import contextlib
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from functools import cache
import json
import math
import os
from pathlib import Path
import re
from typing import Any, NamedTuple

import httpx

from config import settings as config_settings
from framework.llm.model_registry import (
    GEMINI_REASONING_EFFORTS,
    SAMPLING_PARAMETER_NAMES,
    TEXT_VERBOSITY_VALUES,
    ModelSpec,
    SamplingParameter,
    get_canonical_model_id,
    get_code_model_spec,
    get_model_id_aliases,
    get_model_spec,
    get_supported_model_ids,
    is_provider_qualified_catalog_model_id,
    set_catalog_model_specs,
    set_model_catalog_ready,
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
# Cache buckets a refresh may never unpublish out from under a code-pinned rate.
# Unlike input/output, a null here does not make the model unpriced — it silently
# turns a published rate into a billing estimate on the next cache-using turn.
_RETAINED_CACHE_RATE_BUCKETS = ("cached", "cache_write")
# xAI prices are USD cents per 100M tokens; $/1k = value / 10_000_000.
_XAI_PRICE_DIVISOR = 10_000_000
# models.dev costs are USD per 1M tokens; $/1k = value / 1000.
_MODELS_DEV_PRICE_DIVISOR = 1000
_DISCOVERY_REJECTION_LIMIT = 100
_PERSISTED_SNAPSHOT_SCHEMA_VERSION = 5
_PERSISTED_SNAPSHOT_MAX_BYTES = 10 * 1024 * 1024
_RATE_BUCKET_KEYS = frozenset({"input", "output", "cached", "cache_write"})
# Providers with no cache-creation operation AgentFlow can bill: Google, because
# AgentFlow never creates explicit cached-content resources, and xAI, which
# publishes cached-read discounts only. Any upstream cache-write price for these
# advertises an operation that can never occur, so it is dropped at the single
# point where rate tables are built.
_PROVIDERS_WITHOUT_CACHE_WRITE = frozenset({"google", "xai"})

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

_LITELLM_DISCOVERY_PROVIDERS = frozenset({"openai", "anthropic", "gemini", "xai", "bedrock", "openrouter"})
_LITELLM_APP_PROVIDER_BY_ROUTE_PROVIDER = {"gemini": "google"}
_LITELLM_CANONICAL_PREFIX_BY_PROVIDER = {
    "openai": "openai",
    "anthropic": "anthropic",
    "gemini": "gemini",
    "xai": "xai",
    "bedrock": "bedrock",
    "openrouter": "openrouter",
}


class ModelCatalogRefreshError(Exception):
    """A refresh attempt failed; user-facing catalog lists are gated."""


class ModelCatalogDisabledError(Exception):
    """Refresh requested while MODEL_CATALOG_AUTO_REFRESH is off."""


class ModelCatalogSnapshotLoadError(Exception):
    """A persisted catalog snapshot was present but invalid/unreadable."""


@dataclass(frozen=True)
class CatalogFacts:
    """Externally sourced numeric facts for one model.

    Base input/output rates are always present — a model without external
    input/output rates is simply not covered by the snapshot. Cache buckets
    may be ``None`` when the source publishes no rate; billing then rejects a
    non-zero counter for that operation instead of inventing a value.
    """

    cost_per_1k_tokens: dict[str, float | None]
    long_context_token_threshold: int | None = None
    long_context_cost_per_1k_tokens: dict[str, float | None] | None = None
    service_tier_cost_per_1k_tokens: dict[str, dict[str, float | None]] | None = None
    long_context_service_tier_cost_per_1k_tokens: dict[str, dict[str, float | None]] | None = None
    context_window: int | None = None
    max_tokens: int | None = None


@dataclass(frozen=True)
class CatalogSnapshot:
    """One validated, applied catalog refresh."""

    snapshot_id: str
    fetched_at: str
    facts: dict[str, CatalogFacts]
    provenance: dict[str, str]
    discovered: dict[str, ModelSpec] = field(default_factory=dict)
    available_model_ids: frozenset[str] = frozenset()
    # Non-blocking applied findings. The admin status API exposes this as
    # "warnings" for compatibility, but startup logs them at INFO.
    warnings: list[dict[str, Any]] = field(default_factory=list)
    rejected: list[dict[str, Any]] = field(default_factory=list)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _snapshot_age_seconds(fetched_at: str) -> float | None:
    try:
        fetched = datetime.fromisoformat(fetched_at).astimezone(timezone.utc)
    except ValueError:
        return None
    return max(0.0, (datetime.now(timezone.utc) - fetched).total_seconds())


def _model_catalog_snapshot_path() -> Path:
    return Path(config_settings.MODEL_CATALOG_SNAPSHOT_PATH).expanduser()


def _dataclass_payload(value: Any) -> dict[str, Any]:
    payload = {key: item for key, item in asdict(value).items() if item is not None}
    if "supported_sampling_params" in payload:
        payload["supported_sampling_params"] = sorted(payload["supported_sampling_params"])
    return payload


def _catalog_snapshot_to_payload(snapshot: CatalogSnapshot) -> dict[str, Any]:
    return {
        "schema_version": _PERSISTED_SNAPSHOT_SCHEMA_VERSION,
        "stored_at": _utc_now_iso(),
        "snapshot": {
            "snapshot_id": snapshot.snapshot_id,
            "fetched_at": snapshot.fetched_at,
            "facts": {model_id: _dataclass_payload(facts) for model_id, facts in snapshot.facts.items()},
            "provenance": snapshot.provenance,
            "discovered": {model_id: _dataclass_payload(spec) for model_id, spec in snapshot.discovered.items()},
            "available_model_ids": sorted(snapshot.available_model_ids),
            "warnings": snapshot.warnings,
            "rejected": snapshot.rejected,
        },
    }


def _require_mapping(value: Any, *, field_name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog field {field_name!r} must be an object")
    return value


def _require_string_keyed_mapping(value: Any, *, field_name: str) -> dict[str, Any]:
    mapping = _require_mapping(value, field_name=field_name)
    invalid_keys = [key for key in mapping if not isinstance(key, str)]
    if invalid_keys:
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog field {field_name!r} has non-string keys")
    return mapping


def _require_string_value_mapping(value: Any, *, field_name: str) -> dict[str, str]:
    mapping = _require_string_keyed_mapping(value, field_name=field_name)
    invalid_values = [
        key for key, item in mapping.items() if not isinstance(item, str) or not item or item != item.strip()
    ]
    if invalid_values:
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog field {field_name!r} must map strings to non-empty exact strings"
        )
    return dict(mapping)


def _require_finding_list(value: Any, *, field_name: str) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog field {field_name!r} must be a list")
    for item in value:
        if not isinstance(item, dict):
            raise ModelCatalogSnapshotLoadError(f"Persisted model catalog field {field_name!r} must contain objects")
        for key in ("model", "field", "kind"):
            raw = item.get(key)
            if not isinstance(raw, str) or not raw or raw != raw.strip():
                raise ModelCatalogSnapshotLoadError(
                    f"Persisted model catalog field {field_name!r} has invalid finding {key!r}"
                )
        for key in ("source", "reason"):
            raw = item.get(key)
            if raw is not None and (not isinstance(raw, str) or not raw or raw != raw.strip()):
                raise ModelCatalogSnapshotLoadError(
                    f"Persisted model catalog field {field_name!r} has invalid finding {key!r}"
                )
    return value


def _finite_number_is_valid(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def _rate_table_is_valid(value: Any) -> bool:
    """A rate table states all four buckets; ``None`` is the unpublished signal.

    Every table is built by ``_rate_table``, so an absent key is a malformed
    table rather than a second way of saying "unpublished" — which matters
    because billing fails closed on ``None`` and would otherwise have two
    spellings to distinguish.
    """
    if not isinstance(value, dict) or set(value) != _RATE_BUCKET_KEYS:
        return False
    if not all(_finite_number_is_valid(value[key]) and value[key] >= 0 for key in ("input", "output")):
        return False
    return all(
        value.get(key) is None or _finite_number_is_valid(value[key]) and value[key] >= 0
        for key in ("cached", "cache_write")
    )


def _service_tier_table_is_valid(value: Any) -> bool:
    if value is None:
        return True
    if not isinstance(value, dict):
        return False
    return all(
        isinstance(tier, str) and bool(tier) and tier.strip() == tier and _rate_table_is_valid(rates)
        for tier, rates in value.items()
    )


def _optional_positive_int_is_valid(value: Any) -> bool:
    return value is None or (type(value) is int and value > 0)


def _number_is_valid(value: Any) -> bool:
    return _finite_number_is_valid(value)


def _validate_catalog_facts_from_payload(facts: CatalogFacts, *, model_id: str) -> None:
    if not _rate_table_is_valid(facts.cost_per_1k_tokens):
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog facts for {model_id!r} have invalid base rates")
    if facts.long_context_cost_per_1k_tokens is not None and not _rate_table_is_valid(
        facts.long_context_cost_per_1k_tokens
    ):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog facts for {model_id!r} have invalid long-context rates"
        )
    if not _service_tier_table_is_valid(facts.service_tier_cost_per_1k_tokens):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog facts for {model_id!r} have invalid service-tier rates"
        )
    if not _service_tier_table_is_valid(facts.long_context_service_tier_cost_per_1k_tokens):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog facts for {model_id!r} have invalid long-context service-tier rates"
        )
    if not _optional_positive_int_is_valid(facts.long_context_token_threshold):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog facts for {model_id!r} have invalid long-context threshold"
        )
    if not _optional_positive_int_is_valid(facts.context_window):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog facts for {model_id!r} have invalid context window"
        )
    if not _optional_positive_int_is_valid(facts.max_tokens):
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog facts for {model_id!r} have invalid max tokens")


def _catalog_facts_from_payload(value: Any, *, model_id: str) -> CatalogFacts:
    payload = _require_mapping(value, field_name=f"facts.{model_id}")
    try:
        facts = CatalogFacts(**payload)
    except TypeError as exc:
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog facts for {model_id!r} are invalid") from exc
    _validate_catalog_facts_from_payload(facts, model_id=model_id)
    return facts


def _string_list_is_valid(value: Any) -> bool:
    return value is None or isinstance(value, list) and all(isinstance(item, str) for item in value)


def _require_exact_string_list(value: Any, *, field_name: str) -> list[str]:
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item or item != item.strip() for item in value
    ):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog field {field_name!r} must contain non-empty exact strings"
        )
    if len(value) != len(set(value)):
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog field {field_name!r} must not contain duplicates")
    return value


def _string_tuple_is_valid(value: Any) -> bool:
    return value is None or isinstance(value, tuple) and all(isinstance(item, str) for item in value)


def _validate_discovered_spec_from_payload(spec: ModelSpec, *, model_id: str) -> None:
    if not isinstance(spec.name, str) or not spec.name.strip():
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog spec for {model_id!r} has invalid name")
    if type(spec.context_window) is not int or spec.context_window <= 0:
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog spec for {model_id!r} has invalid context window")
    if not isinstance(spec.provider, str) or not spec.provider or spec.provider != spec.provider.strip():
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog spec for {model_id!r} has invalid provider")
    if not isinstance(spec.description, str):
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog spec for {model_id!r} has invalid description")
    if not _rate_table_is_valid(spec.cost_per_1k_tokens):
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog spec for {model_id!r} has invalid base rates")
    if spec.long_context_cost_per_1k_tokens is not None and not _rate_table_is_valid(
        spec.long_context_cost_per_1k_tokens
    ):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog spec for {model_id!r} has invalid long-context rates"
        )
    if not _service_tier_table_is_valid(spec.service_tier_cost_per_1k_tokens):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog spec for {model_id!r} has invalid service-tier rates"
        )
    if not _service_tier_table_is_valid(spec.long_context_service_tier_cost_per_1k_tokens):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog spec for {model_id!r} has invalid long-context service-tier rates"
        )
    if not _optional_positive_int_is_valid(spec.long_context_token_threshold):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog spec for {model_id!r} has invalid long-context threshold"
        )
    if not _optional_positive_int_is_valid(spec.max_tokens):
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog spec for {model_id!r} has invalid max tokens")
    if (
        not all(
            _number_is_valid(value) for value in (spec.min_temperature, spec.default_temperature, spec.max_temperature)
        )
        or not spec.min_temperature <= spec.default_temperature <= spec.max_temperature
    ):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog spec for {model_id!r} has invalid temperature bounds"
        )
    if any(
        not isinstance(value, bool)
        for value in (
            spec.supports_vision,
            spec.supports_tools,
            spec.supports_json_schema_response_format,
            spec.supports_prompt_caching,
        )
    ):
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog spec for {model_id!r} has invalid bool flags")
    if not isinstance(spec.supported_sampling_params, frozenset) or not all(
        isinstance(item, str) and item in SAMPLING_PARAMETER_NAMES for item in spec.supported_sampling_params
    ):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog spec for {model_id!r} has invalid supported_sampling_params"
        )
    if not _string_list_is_valid(spec.supported_reasoning_efforts):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog spec for {model_id!r} has invalid reasoning efforts"
        )
    if not _string_tuple_is_valid(spec.supported_text_verbosity):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog spec for {model_id!r} has invalid supported_text_verbosity"
        )
    if spec.thinking_mechanism not in {None, "budget", "adaptive"}:
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog spec for {model_id!r} has invalid thinking mechanism"
        )
    if not isinstance(spec.released_at, str) or not spec.released_at or spec.released_at != spec.released_at.strip():
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog spec for {model_id!r} has invalid release date")
    try:
        datetime.fromisoformat(spec.released_at)
    except ValueError as exc:
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog spec for {model_id!r} has invalid release date"
        ) from exc
    if (
        not isinstance(spec.catalog_source, str)
        or not spec.catalog_source
        or spec.catalog_source != spec.catalog_source.strip()
    ):
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog spec for {model_id!r} has invalid catalog source")
    if spec.catalog_discovered_at is not None and (
        not isinstance(spec.catalog_discovered_at, str)
        or not spec.catalog_discovered_at
        or spec.catalog_discovered_at != spec.catalog_discovered_at.strip()
    ):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog spec for {model_id!r} has invalid discovery timestamp"
        )


def _model_spec_from_payload(value: Any, *, model_id: str) -> ModelSpec:
    payload = _require_mapping(value, field_name=f"discovered.{model_id}")
    spec_payload = dict(payload)
    for capability_field in ("supports_tools", "supported_sampling_params"):
        if capability_field not in spec_payload:
            raise ModelCatalogSnapshotLoadError(
                f"Persisted model catalog spec for {model_id!r} is missing {capability_field}"
            )
    raw_sampling_params = spec_payload["supported_sampling_params"]
    if not isinstance(raw_sampling_params, list) or any(
        not isinstance(item, str) or item not in SAMPLING_PARAMETER_NAMES for item in raw_sampling_params
    ):
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog spec for {model_id!r} has invalid supported_sampling_params"
        )
    spec_payload["supported_sampling_params"] = frozenset(raw_sampling_params)
    verbosity = spec_payload.get("supported_text_verbosity")
    if verbosity is not None:
        if not isinstance(verbosity, list) or any(not isinstance(item, str) for item in verbosity):
            raise ModelCatalogSnapshotLoadError(
                f"Persisted model catalog spec for {model_id!r} has invalid supported_text_verbosity"
            )
        spec_payload["supported_text_verbosity"] = tuple(verbosity)
    try:
        spec = ModelSpec(**spec_payload)
    except TypeError as exc:
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog spec for {model_id!r} is invalid") from exc
    _validate_discovered_spec_from_payload(spec, model_id=model_id)
    return spec


def _catalog_snapshot_from_payload(payload: Any) -> CatalogSnapshot:
    root = _require_mapping(payload, field_name="root")
    if root.get("schema_version") != _PERSISTED_SNAPSHOT_SCHEMA_VERSION:
        raise ModelCatalogSnapshotLoadError("Persisted model catalog snapshot schema version is unsupported")

    snapshot_payload = _require_mapping(root.get("snapshot"), field_name="snapshot")
    snapshot_id = snapshot_payload.get("snapshot_id")
    fetched_at = snapshot_payload.get("fetched_at")
    if not isinstance(snapshot_id, str) or not snapshot_id or snapshot_id.strip() != snapshot_id:
        raise ModelCatalogSnapshotLoadError("Persisted model catalog snapshot_id must be a non-empty string")
    if not isinstance(fetched_at, str) or not fetched_at or fetched_at.strip() != fetched_at:
        raise ModelCatalogSnapshotLoadError("Persisted model catalog fetched_at must be a non-empty string")
    try:
        datetime.fromisoformat(fetched_at)
    except ValueError as exc:
        raise ModelCatalogSnapshotLoadError("Persisted model catalog fetched_at must be an ISO timestamp") from exc

    raw_facts = _require_string_keyed_mapping(snapshot_payload.get("facts"), field_name="facts")
    unknown_fact_ids = sorted(set(raw_facts) - set(get_supported_model_ids()))
    if unknown_fact_ids:
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog facts reference unknown code-owned model ids: {', '.join(unknown_fact_ids)}"
        )
    raw_provenance = _require_string_value_mapping(snapshot_payload.get("provenance"), field_name="provenance")
    unknown_provenance_ids = sorted(set(raw_provenance) - set(get_supported_model_ids()))
    if unknown_provenance_ids:
        raise ModelCatalogSnapshotLoadError(
            "Persisted model catalog provenance references unknown code-owned model ids: "
            f"{', '.join(unknown_provenance_ids)}"
        )
    missing_provenance_ids = sorted(set(raw_facts) - set(raw_provenance))
    if missing_provenance_ids:
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog facts are missing provenance entries: {', '.join(missing_provenance_ids)}"
        )
    raw_discovered = _require_string_keyed_mapping(snapshot_payload.get("discovered"), field_name="discovered")
    available_model_ids = _require_exact_string_list(
        snapshot_payload.get("available_model_ids"),
        field_name="available_model_ids",
    )
    invalid_available_ids = sorted(
        model_id
        for model_id in available_model_ids
        if not is_provider_qualified_catalog_model_id(model_id)
        or (get_canonical_model_id(model_id) is not None and get_canonical_model_id(model_id) != model_id)
    )
    if invalid_available_ids:
        raise ModelCatalogSnapshotLoadError(
            "Persisted model catalog available_model_ids must contain provider-qualified ids: "
            f"{', '.join(invalid_available_ids)}"
        )
    warnings = _require_finding_list(snapshot_payload.get("warnings"), field_name="warnings")
    rejected = _require_finding_list(snapshot_payload.get("rejected"), field_name="rejected")

    return CatalogSnapshot(
        snapshot_id=snapshot_id,
        fetched_at=fetched_at,
        facts={
            model_id: _catalog_facts_from_payload(value, model_id=model_id) for model_id, value in raw_facts.items()
        },
        provenance=raw_provenance,
        discovered={
            model_id: _model_spec_from_payload(value, model_id=model_id) for model_id, value in raw_discovered.items()
        },
        available_model_ids=frozenset(available_model_ids),
        warnings=warnings,
        rejected=rejected,
    )


def _read_persisted_catalog_snapshot() -> CatalogSnapshot | None:
    path = _model_catalog_snapshot_path()
    if not path.exists():
        return None
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog snapshot at {path} could not be statted") from exc
    if size > _PERSISTED_SNAPSHOT_MAX_BYTES:
        raise ModelCatalogSnapshotLoadError(
            f"Persisted model catalog snapshot at {path} is too large "
            f"({size} bytes > {_PERSISTED_SNAPSHOT_MAX_BYTES} bytes)"
        )
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ModelCatalogSnapshotLoadError(f"Persisted model catalog snapshot at {path} could not be read") from exc
    return _catalog_snapshot_from_payload(payload)


def _write_persisted_catalog_snapshot(snapshot: CatalogSnapshot) -> Path:
    path = _model_catalog_snapshot_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = _catalog_snapshot_to_payload(snapshot)
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp_path.write_text(encoded, encoding="utf-8")
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            with contextlib.suppress(OSError):
                tmp_path.unlink()
    return path


# Per-1k USD rates round to 12 decimals: enough for any real rate (the
# smallest catalog rates are ~1e-08 per 1k) while flushing binary float noise
# from the per-token -> per-1k conversion that would otherwise register as
# drift against exact code-registry values.
_RATE_DECIMALS = 12


def _per_1k(value: Any) -> float | None:
    """Convert a per-token USD rate to per-1k; None for missing/non-numeric."""
    if not _finite_number_is_valid(value):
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
    if not rate.is_finite() or rate < 0:
        return None
    return round(float(rate * Decimal(1000)), _RATE_DECIMALS)


def _xai_per_1k(value: Any) -> float | None:
    """Convert an xAI cents-per-100M-tokens price to USD per 1k tokens."""
    if not _finite_number_is_valid(value):
        return None
    return round(float(value) / _XAI_PRICE_DIVISOR, _RATE_DECIMALS)


def _rate_table(
    *,
    provider: str,
    input_rate: float,
    output_rate: float,
    cached: float | None,
    cache_write: float | None,
) -> dict[str, float | None]:
    """Build the one canonical four-bucket rate table.

    Every rate table this module produces goes through here, so the rule that a
    provider without a usable cache-creation operation never carries a
    cache-write rate is stated once.
    """
    return {
        "input": input_rate,
        "output": output_rate,
        "cached": cached,
        "cache_write": None if provider in _PROVIDERS_WITHOUT_CACHE_WRITE else cache_write,
    }


def _positive_int(value: Any) -> int | None:
    if type(value) is int:
        return value if value > 0 else None
    if isinstance(value, float) and value.is_integer() and value > 0:
        return int(value)
    if isinstance(value, bool):
        return None
    return None


def _catalog_date(fetched_at: str) -> str:
    return datetime.fromisoformat(fetched_at).date().isoformat()


def _date_from_unix_timestamp(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(float(value), timezone.utc).date().isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _as_string_set(value: Any) -> set[str]:
    if not isinstance(value, list):
        return set()
    return {item for item in value if isinstance(item, str)}


def _sampling_params_from_source(
    value: Any,
    *,
    source: str,
    model: str,
    source_field: str,
    warnings: list[dict[str, Any]],
) -> frozenset[SamplingParameter]:
    """Derive sampling support from an explicit provider parameter list.

    A missing or malformed source list is a source-quality warning, not a
    third capability state: every configurable sampling parameter is disabled.
    A valid list contributes only exact membership for known sampling fields.
    """
    if value is None:
        _record_discovery_warning(
            warnings,
            source=source,
            model=model,
            field="supported_sampling_params",
            kind="missing_capability_metadata",
            reason=f"source field {source_field!r} is missing; sampling parameters are disabled",
        )
        return frozenset()
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item or item != item.strip() for item in value
    ):
        _record_discovery_warning(
            warnings,
            source=source,
            model=model,
            field="supported_sampling_params",
            kind="invalid_capability_metadata",
            reason=f"{source_field!r} must be a list of non-empty strings; sampling parameters disabled",
        )
        return frozenset()
    return frozenset(item for item in value if item in SAMPLING_PARAMETER_NAMES)


def _display_name_from_model_id(model_id: str) -> str:
    bare = model_id.rsplit("/", 1)[-1]
    return bare.replace("-", " ").replace("_", " ").title()


def _record_discovery_rejection(
    rejected: list[dict[str, Any]],
    *,
    source: str,
    model: str,
    kind: str,
    reason: str,
) -> None:
    safe_increment("model_catalog.discovery_rejected", tags=[f"source:{source}", f"kind:{kind}"])
    if len(rejected) >= _DISCOVERY_REJECTION_LIMIT:
        return
    rejected.append(
        {
            "model": model,
            "source": source,
            "kind": kind,
            "field": "discovered",
            "reason": reason,
        }
    )


def _record_discovery_warning(
    warnings: list[dict[str, Any]],
    *,
    source: str,
    model: str,
    field: str,
    kind: str,
    reason: str,
) -> None:
    safe_increment("model_catalog.warning", tags=[f"source:{source}", f"kind:{kind}"])
    if len(warnings) >= _DISCOVERY_REJECTION_LIMIT:
        return
    warnings.append(
        {
            "model": model,
            "source": source,
            "field": field,
            "kind": kind,
            "reason": reason,
        }
    )


def _temperature_bounds_for_provider(app_provider: str) -> tuple[float, float, float]:
    if app_provider in {"anthropic", "bedrock", "google"}:
        return 0.7, 0.0, 1.0
    return 0.7, 0.0, 2.0


def _reasoning_efforts_for_discovered_model(app_provider: str, entry: dict[str, Any]) -> list[str] | None:
    if entry.get("supports_reasoning") is not True:
        return None
    if app_provider == "google":
        return list(GEMINI_REASONING_EFFORTS)
    if app_provider in {"openai", "xai"}:
        efforts = ["none", "low", "medium", "high"]
        if entry.get("supports_xhigh_reasoning_effort") is True:
            efforts.append("xhigh")
        return efforts
    return None


def _text_verbosity_for_params(params: set[str]) -> tuple[str, ...] | None:
    return TEXT_VERBOSITY_VALUES if "verbosity" in params else None


def _canonical_litellm_discovery_id(raw_model_id: str, route_provider: str) -> str | None:
    prefix = _LITELLM_CANONICAL_PREFIX_BY_PROVIDER.get(route_provider)
    if prefix is None:
        return None
    if raw_model_id.startswith("ft:"):
        return None
    if raw_model_id.startswith(f"{prefix}/"):
        return raw_model_id
    if "/" in raw_model_id:
        return None
    return f"{prefix}/{raw_model_id}"


def _rates_for_discovered_litellm_model(
    entry: dict[str, Any],
    *,
    provider: str,
) -> dict[str, float | None] | None:
    input_rate = _per_1k(entry.get("input_cost_per_token"))
    output_rate = _per_1k(entry.get("output_cost_per_token"))
    if input_rate is None or output_rate is None:
        return None

    return _rate_table(
        provider=provider,
        input_rate=input_rate,
        output_rate=output_rate,
        cached=_per_1k(entry.get("cache_read_input_token_cost")),
        cache_write=_per_1k(entry.get("cache_creation_input_token_cost")),
    )


def _discover_litellm_models(
    raw_map: dict[str, Any],
    *,
    fetched_at: str,
    static_model_ids: set[str],
) -> tuple[dict[str, ModelSpec], list[dict[str, Any]], list[dict[str, Any]]]:
    discovered: dict[str, ModelSpec] = {}
    rejected: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    discovered_at = _catalog_date(fetched_at)

    for raw_model_id, raw_entry in raw_map.items():
        if not isinstance(raw_model_id, str) or not isinstance(raw_entry, dict):
            continue
        route_provider = raw_entry.get("litellm_provider")
        if not isinstance(route_provider, str) or route_provider not in _LITELLM_DISCOVERY_PROVIDERS:
            continue
        canonical_id = _canonical_litellm_discovery_id(raw_model_id, route_provider)
        if canonical_id is None:
            continue
        canonical_id = get_canonical_model_id(canonical_id) or canonical_id
        if not is_provider_qualified_catalog_model_id(canonical_id):
            _record_discovery_rejection(
                rejected,
                source="litellm",
                model=canonical_id,
                kind="invalid_model_id",
                reason="model id is not an exact provider-qualified catalog id",
            )
            continue
        if canonical_id in static_model_ids:
            continue
        if not _litellm_entry_is_active(raw_entry, fetched_at=fetched_at):
            continue
        if raw_entry.get("mode") != "chat":
            continue

        app_provider = _LITELLM_APP_PROVIDER_BY_ROUTE_PROVIDER.get(route_provider, route_provider)
        rates = _rates_for_discovered_litellm_model(raw_entry, provider=app_provider)
        if rates is None:
            _record_discovery_rejection(
                rejected,
                source="litellm",
                model=canonical_id,
                kind="missing_price",
                reason="model lacks required live input/output pricing facts",
            )
            continue
        context_window = _positive_int(raw_entry.get("max_input_tokens"))
        if context_window is None:
            _record_discovery_rejection(
                rejected,
                source="litellm",
                model=canonical_id,
                kind="missing_context_window",
                reason="model lacks a positive live context window",
            )
            continue

        raw_params = raw_entry.get("supported_openai_params")
        params = _as_string_set(raw_params)
        supported_sampling_params = (
            frozenset()
            if raw_entry.get("supports_sampling_params") is False
            else _sampling_params_from_source(
                raw_params,
                source="litellm",
                model=canonical_id,
                source_field="supported_openai_params",
                warnings=warnings,
            )
        )
        default_temperature, min_temperature, max_temperature = _temperature_bounds_for_provider(app_provider)
        discovered[canonical_id] = ModelSpec(
            name=_display_name_from_model_id(canonical_id),
            context_window=context_window,
            provider=app_provider,
            description=f"Catalog-discovered {app_provider} chat model from LiteLLM",
            supported_reasoning_efforts=_reasoning_efforts_for_discovered_model(app_provider, raw_entry),
            cost_per_1k_tokens=rates,
            max_tokens=_positive_int(raw_entry.get("max_output_tokens")),
            default_temperature=default_temperature,
            min_temperature=min_temperature,
            max_temperature=max_temperature,
            supports_vision=raw_entry.get("supports_vision") is True,
            supports_tools=raw_entry.get("supports_function_calling") is True,
            supports_json_schema_response_format=raw_entry.get("supports_response_schema") is True,
            supported_text_verbosity=_text_verbosity_for_params(params),
            supports_prompt_caching=raw_entry.get("supports_prompt_caching") is True,
            supported_sampling_params=supported_sampling_params,
            released_at=discovered_at,
            catalog_source="litellm",
            catalog_discovered_at=fetched_at,
        )

    return discovered, rejected, warnings


def _openrouter_modalities(entry: dict[str, Any]) -> tuple[set[str], set[str]]:
    architecture = entry.get("architecture")
    if not isinstance(architecture, dict):
        return set(), set()
    return _as_string_set(architecture.get("input_modalities")), _as_string_set(architecture.get("output_modalities"))


def _openrouter_discovered_spec(
    openrouter_model_id: str,
    entry: dict[str, Any],
    *,
    fetched_at: str,
    warnings: list[dict[str, Any]],
) -> tuple[ModelSpec | None, dict[str, Any] | None]:
    input_modalities, output_modalities = _openrouter_modalities(entry)
    if input_modalities and "text" not in input_modalities:
        return None, {
            "kind": "unsupported_modality",
            "reason": "OpenRouter model does not accept text input",
        }
    if output_modalities and "text" not in output_modalities:
        return None, {
            "kind": "unsupported_modality",
            "reason": "OpenRouter model does not produce text output",
        }

    pricing = entry.get("pricing")
    if not isinstance(pricing, dict):
        return None, {"kind": "missing_price", "reason": "OpenRouter entry lacks pricing"}
    input_rate = _decimal_per_1k(pricing.get("prompt"))
    output_rate = _decimal_per_1k(pricing.get("completion"))
    if input_rate is None or output_rate is None:
        return None, {"kind": "missing_price", "reason": "OpenRouter entry lacks prompt/completion rates"}
    cached_rate = _decimal_per_1k(pricing.get("input_cache_read"))
    cache_write_rate = _decimal_per_1k(pricing.get("input_cache_write"))

    top_provider = entry.get("top_provider")
    if not isinstance(top_provider, dict):
        top_provider = {}
    context_window = _positive_int(entry.get("context_length")) or _positive_int(top_provider.get("context_length"))
    if context_window is None:
        return None, {"kind": "missing_context_window", "reason": "OpenRouter entry lacks context_length"}

    raw_supported_params = entry.get("supported_parameters")
    supported_params = _as_string_set(raw_supported_params)
    supported_sampling_params = _sampling_params_from_source(
        raw_supported_params,
        source="openrouter",
        model=f"{OPENROUTER_PROVIDER_ID}/{openrouter_model_id}",
        source_field="supported_parameters",
        warnings=warnings,
    )
    name = entry.get("name")
    if not isinstance(name, str) or not name.strip():
        name = _display_name_from_model_id(openrouter_model_id)
    return (
        ModelSpec(
            name=name.strip(),
            context_window=context_window,
            provider=OPENROUTER_PROVIDER_ID,
            description=f"Catalog-discovered OpenRouter chat model: {openrouter_model_id}",
            cost_per_1k_tokens={
                "input": input_rate,
                "output": output_rate,
                "cached": cached_rate,
                "cache_write": cache_write_rate,
            },
            max_tokens=_positive_int(top_provider.get("max_completion_tokens")),
            default_temperature=0.7,
            max_temperature=2.0,
            supports_vision="image" in input_modalities,
            supports_tools="tools" in supported_params,
            supports_json_schema_response_format=bool({"structured_outputs", "json_schema"} & supported_params),
            supported_text_verbosity=_text_verbosity_for_params(supported_params),
            supports_prompt_caching=pricing.get("input_cache_read") is not None
            or pricing.get("input_cache_write") is not None,
            supported_sampling_params=supported_sampling_params,
            released_at=_date_from_unix_timestamp(entry.get("created")) or _catalog_date(fetched_at),
            catalog_source="openrouter",
            catalog_discovered_at=fetched_at,
        ),
        None,
    )


def _discover_openrouter_models(
    openrouter_models: dict[str, dict[str, Any]],
    *,
    fetched_at: str,
    static_model_ids: set[str],
) -> tuple[dict[str, ModelSpec], list[dict[str, Any]], list[dict[str, Any]]]:
    discovered: dict[str, ModelSpec] = {}
    rejected: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    for openrouter_model_id, entry in openrouter_models.items():
        canonical_id = f"{OPENROUTER_PROVIDER_ID}/{openrouter_model_id}"
        if not is_provider_qualified_catalog_model_id(canonical_id):
            _record_discovery_rejection(
                rejected,
                source="openrouter",
                model=canonical_id,
                kind="invalid_model_id",
                reason="model id is not an exact provider-qualified catalog id",
            )
            continue
        if canonical_id in static_model_ids:
            continue
        spec, rejection = _openrouter_discovered_spec(
            openrouter_model_id,
            entry,
            fetched_at=fetched_at,
            warnings=warnings,
        )
        if spec is None:
            _record_discovery_rejection(
                rejected,
                source="openrouter",
                model=canonical_id,
                kind=rejection["kind"] if rejection else "invalid",
                reason=rejection["reason"] if rejection else "OpenRouter model could not be converted",
            )
            continue
        discovered[canonical_id] = spec
    return discovered, rejected, warnings


def _merge_discovered_models(
    target: dict[str, ModelSpec],
    target_rejections: list[dict[str, Any]],
    *,
    incoming: dict[str, ModelSpec],
    target_warnings: list[dict[str, Any]],
) -> None:
    for model_id, spec in incoming.items():
        if model_id in target:
            existing = target[model_id]
            if existing.supported_sampling_params != spec.supported_sampling_params:
                agreed_sampling_params = existing.supported_sampling_params & spec.supported_sampling_params
                target[model_id] = replace(existing, supported_sampling_params=agreed_sampling_params)
                _record_discovery_warning(
                    target_warnings,
                    source=spec.catalog_source or "unknown",
                    model=model_id,
                    field="supported_sampling_params",
                    kind="conflicting_capability_metadata",
                    reason=(
                        f"{existing.catalog_source or 'existing'} and {spec.catalog_source or 'incoming'} "
                        "disagree; only parameters affirmed by both sources remain enabled"
                    ),
                )
                continue
            _record_discovery_rejection(
                target_rejections,
                source=spec.catalog_source or "unknown",
                model=model_id,
                kind="duplicate_model_id",
                reason=f"model id was already discovered from {existing.catalog_source or 'unknown'}",
            )
            continue
        target[model_id] = spec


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


def _find_litellm_entry(canonical_id: str, raw_map: dict[str, Any]) -> dict[str, Any] | None:
    candidates = model_cost_candidates(canonical_id)
    for alias in get_model_id_aliases(canonical_id):
        candidates.extend(model_cost_candidates(alias))
    for candidate in dict.fromkeys(candidates):
        found = raw_map.get(candidate)
        if isinstance(found, dict):
            return found
    return None


def _litellm_entry_is_active(entry: dict[str, Any], *, fetched_at: str) -> bool:
    raw_date = entry.get("deprecation_date")
    if raw_date is None:
        return True
    if not isinstance(raw_date, str) or not raw_date:
        return False
    try:
        return datetime.fromisoformat(raw_date).date() > datetime.fromisoformat(fetched_at).date()
    except ValueError:
        return False


def _litellm_available_model_ids(
    raw_map: dict[str, Any],
    canonical_ids: list[str],
    *,
    fetched_at: str,
) -> frozenset[str]:
    """Return exact provider IDs currently published and not sunset by LiteLLM."""
    retired_ids = {
        canonical_id
        for canonical_id in canonical_ids
        if (entry := _find_litellm_entry(canonical_id, raw_map)) is not None
        and not _litellm_entry_is_active(entry, fetched_at=fetched_at)
    }
    available = {
        canonical_id
        for canonical_id in canonical_ids
        if (entry := _find_litellm_entry(canonical_id, raw_map)) is not None
        and _litellm_entry_is_active(entry, fetched_at=fetched_at)
    }
    for raw_model_id, raw_entry in raw_map.items():
        if not isinstance(raw_model_id, str) or not isinstance(raw_entry, dict):
            continue
        if not _litellm_entry_is_active(raw_entry, fetched_at=fetched_at):
            continue
        route_provider = raw_entry.get("litellm_provider")
        if not isinstance(route_provider, str):
            continue
        canonical_id = _canonical_litellm_discovery_id(raw_model_id, route_provider)
        if canonical_id is None and is_provider_qualified_catalog_model_id(raw_model_id):
            canonical_id = raw_model_id
        if canonical_id is not None and is_provider_qualified_catalog_model_id(canonical_id):
            canonical_id = get_canonical_model_id(canonical_id) or canonical_id
            if canonical_id not in retired_ids:
                available.add(canonical_id)
    return frozenset(available)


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
    *,
    provider: str,
    base_rates: dict[str, float | None],
    key_suffix: str,
) -> dict[str, float | None] | None:
    """Parse one non-context service-tier rate table from LiteLLM map keys."""
    input_rate = _per_1k(entry.get(f"input_cost_per_token_{key_suffix}"))
    output_rate = _per_1k(entry.get(f"output_cost_per_token_{key_suffix}"))
    if input_rate is None or output_rate is None:
        return None

    cached_rate = _per_1k(entry.get(f"cache_read_input_token_cost_{key_suffix}"))
    if cached_rate is None:
        cached_rate = base_rates.get("cached")
    cache_write_rate = _per_1k(entry.get(f"cache_creation_input_token_cost_{key_suffix}"))
    if cache_write_rate is None:
        cache_write_rate = base_rates.get("cache_write")
    return _rate_table(
        provider=provider,
        input_rate=input_rate,
        output_rate=output_rate,
        cached=cached_rate,
        cache_write=cache_write_rate,
    )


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
    *,
    provider: str,
    base_rates: dict[str, float | None],
    long_context_rates: dict[str, float | None] | None,
) -> tuple[dict[str, dict[str, float | None]] | None, dict[str, dict[str, float | None]] | None]:
    """Parse published service-tier pricing tables from LiteLLM metadata."""
    service_rates: dict[str, dict[str, float | None]] = {}
    long_service_rates: dict[str, dict[str, float | None]] = {}
    for service_tier, key_suffix in _SERVICE_TIER_KEY_SUFFIXES.items():
        rates = _litellm_service_tier_rates(
            entry,
            provider=provider,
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
            tier_cached = (
                long_context_rates.get("cached") if long_context_rates is not None else base_rates.get("cached")
            )
        tier_cache_write = long_tier.cache_write
        if tier_cache_write is None:
            tier_cache_write = (
                long_context_rates.get("cache_write")
                if long_context_rates is not None
                else base_rates.get("cache_write")
            )
        long_service_rates[service_tier] = _rate_table(
            provider=provider,
            input_rate=long_tier.input,
            output_rate=long_tier.output,
            cached=tier_cached,
            cache_write=tier_cache_write,
        )
    return service_rates or None, long_service_rates or None


def _litellm_facts(canonical_id: str, code_spec: ModelSpec, raw_map: dict[str, Any]) -> CatalogFacts | None:
    """Normalize one model's LiteLLM entry into overlay facts.

    Returns None when the map doesn't cover the model (no entry, or missing
    input/output rates) — the model then keeps its code facts.
    """
    if canonical_id.startswith(f"{OPENROUTER_PROVIDER_ID}/"):
        return None

    entry = _find_litellm_entry(canonical_id, raw_map)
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
        cached_rate = code_rates.get("cached")
    cache_write_rate = _per_1k(entry.get("cache_creation_input_token_cost"))
    if cache_write_rate is None:
        cache_write_rate = code_rates.get("cache_write")
    base_rates = _rate_table(
        provider=code_spec.provider,
        input_rate=input_rate,
        output_rate=output_rate,
        cached=cached_rate,
        cache_write=cache_write_rate,
    )

    threshold: int | None = None
    tier_rates: dict[str, float | None] | None = None
    tier = _parse_litellm_tier(entry)
    if tier is not None:
        threshold = tier.threshold_tokens
        code_tier = code_spec.long_context_cost_per_1k_tokens
        tier_cached = tier.cached
        if tier_cached is None:
            tier_cached = code_tier["cached"] if code_tier is not None else cached_rate
        tier_cache_write = tier.cache_write
        if tier_cache_write is None:
            tier_cache_write = code_tier.get("cache_write") if code_tier is not None else code_rates.get("cache_write")
        tier_rates = _rate_table(
            provider=code_spec.provider,
            input_rate=tier.input,
            output_rate=tier.output,
            cached=tier_cached,
            cache_write=tier_cache_write,
        )
    service_tier_rates, long_context_service_tier_rates = _litellm_service_tier_tables(
        entry,
        provider=code_spec.provider,
        base_rates=base_rates,
        long_context_rates=tier_rates,
    )

    return CatalogFacts(
        cost_per_1k_tokens=base_rates,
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
    cache_write_rate = _decimal_per_1k(pricing.get("input_cache_write"))
    top_provider = entry.get("top_provider")
    if not isinstance(top_provider, dict):
        top_provider = {}
    context_window = _positive_int(entry.get("context_length")) or _positive_int(top_provider.get("context_length"))
    max_tokens = _positive_int(top_provider.get("max_completion_tokens"))
    if max_tokens is None:
        max_tokens = code_spec.max_tokens
    return CatalogFacts(
        cost_per_1k_tokens=_rate_table(
            provider=code_spec.provider,
            input_rate=input_rate,
            output_rate=output_rate,
            cached=cached_rate,
            cache_write=cache_write_rate,
        ),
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
    as it provides both base input and output rates. xAI publishes cached-read
    pricing but no separate cache-creation bucket, which ``_rate_table``
    enforces for every table here.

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
            cost_per_1k_tokens=_rate_table(
                provider=code_spec.provider,
                input_rate=input_rate,
                output_rate=output_rate,
                cached=cached_rate,
                cache_write=None,
            ),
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
            long_context_cost_per_1k_tokens=_rate_table(
                provider=code_spec.provider,
                input_rate=tier_input,
                output_rate=tier_output,
                cached=merged.cost_per_1k_tokens["cached"],
                cache_write=None,
            ),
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
            if _finite_number_is_valid(value):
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


def _retain_published_cache_rates(
    canonical_id: str,
    code_spec: ModelSpec,
    facts: CatalogFacts,
) -> tuple[CatalogFacts, list[dict[str, Any]]]:
    """Restore code-pinned cache rates a refresh stopped publishing.

    A dynamic source that drops ``input_cache_read`` / ``input_cache_write`` for
    a curated route would null a rate the code registry pins, and the next
    cache-using turn on that route would then be billed off an estimate rather
    than the rate we published. The refresh keeps every other fact it carries;
    only the dropped bucket reverts to the code rate, and each reversion emits a
    non-blocking finding.

    Buckets the code registry itself leaves unpublished stay unpublished, so a
    later refresh can still clear a stale dynamic overlay.
    """
    findings: list[dict[str, Any]] = []

    def _retained(
        table_name: str,
        new_table: dict[str, float | None],
        code_table: dict[str, float | None],
    ) -> dict[str, float | None]:
        retained = new_table
        for bucket in _RETAINED_CACHE_RATE_BUCKETS:
            code_rate = code_table.get(bucket)
            # A zero code rate is skipped deliberately: restoring it would trip
            # the zero_rate rejection and discard the whole refresh.
            if not code_rate or retained.get(bucket) is not None:
                continue
            retained = {**retained, bucket: code_rate}
            findings.append(
                _finding(canonical_id, f"{table_name}.{bucket}", "retained_published_rate", code_rate, code_rate)
            )
        return retained

    def _retained_tiers(
        table_name: str,
        new_tables: dict[str, dict[str, float | None]] | None,
        code_tables: dict[str, dict[str, float | None]],
        code_default: dict[str, float | None],
    ) -> dict[str, dict[str, float | None]] | None:
        if new_tables is None:
            return None
        return {
            service_tier: _retained(f"{table_name}.{service_tier}", rates, code_tables.get(service_tier, code_default))
            for service_tier, rates in new_tables.items()
        }

    code_rates = code_spec.cost_per_1k_tokens or {}
    code_tier_rates = code_spec.long_context_cost_per_1k_tokens
    new_tier_rates = facts.long_context_cost_per_1k_tokens
    retained_facts = replace(
        facts,
        cost_per_1k_tokens=_retained("cost_per_1k_tokens", facts.cost_per_1k_tokens, code_rates),
        long_context_cost_per_1k_tokens=(
            None
            if new_tier_rates is None
            else _retained("long_context_cost_per_1k_tokens", new_tier_rates, code_tier_rates or code_rates)
        ),
        service_tier_cost_per_1k_tokens=_retained_tiers(
            "service_tier_cost_per_1k_tokens",
            facts.service_tier_cost_per_1k_tokens,
            code_spec.service_tier_cost_per_1k_tokens or {},
            code_rates,
        ),
        long_context_service_tier_cost_per_1k_tokens=_retained_tiers(
            "long_context_service_tier_cost_per_1k_tokens",
            facts.long_context_service_tier_cost_per_1k_tokens,
            code_spec.long_context_service_tier_cost_per_1k_tokens or {},
            code_tier_rates or code_rates,
        ),
    )
    return retained_facts, findings


def _validate_model_facts(
    canonical_id: str,
    effective_spec: ModelSpec,
    facts: CatalogFacts,
) -> dict[str, Any] | None:
    """Return a rejection finding for out-of-bounds facts, or None when valid.

    Bounds and zero-rate checks use the currently effective rates so bad facts
    cannot ratchet in. Runs after :func:`_retain_published_cache_rates`, which
    already restored any pinned cache rate the refresh dropped.
    """
    new_tier_rates = facts.long_context_cost_per_1k_tokens
    rate_tables: list[tuple[str, dict[str, float | None]]] = [("cost_per_1k_tokens", facts.cost_per_1k_tokens)]
    if new_tier_rates is not None:
        rate_tables.append(("long_context_cost_per_1k_tokens", new_tier_rates))
    for service_tier, rates in (facts.service_tier_cost_per_1k_tokens or {}).items():
        rate_tables.append((f"service_tier_cost_per_1k_tokens.{service_tier}", rates))
    for service_tier, rates in (facts.long_context_service_tier_cost_per_1k_tokens or {}).items():
        rate_tables.append((f"long_context_service_tier_cost_per_1k_tokens.{service_tier}", rates))
    for table_name, table in rate_tables:
        for key, value in table.items():
            if value is None:
                continue
            if not _finite_number_is_valid(value):
                return _finding(canonical_id, f"{table_name}.{key}", "non_finite_rate", None, value)
            if value < 0:
                return _finding(canonical_id, f"{table_name}.{key}", "negative_rate", None, value)

    def _invalid_rate_transition(
        table_name: str,
        new_table: dict[str, float | None],
        current_table: dict[str, float | None],
    ) -> dict[str, Any] | None:
        for key, value in new_table.items():
            current = current_table.get(key)
            if value == 0 and current is not None and current > 0:
                return _finding(canonical_id, f"{table_name}.{key}", "zero_rate", current, 0)
        return None

    new_rates = facts.cost_per_1k_tokens
    effective_rates = effective_spec.cost_per_1k_tokens or {}
    if finding := _invalid_rate_transition("cost_per_1k_tokens", new_rates, effective_rates):
        return finding

    for key in ("input", "output"):
        current = effective_rates.get(key)
        if _rate_change_out_of_bounds(current, new_rates[key]):
            return _finding(
                canonical_id, f"cost_per_1k_tokens.{key}", "rate_change_exceeds_bounds", current, new_rates[key]
            )

    effective_service_rates = effective_spec.service_tier_cost_per_1k_tokens or {}
    for service_tier, rates in (facts.service_tier_cost_per_1k_tokens or {}).items():
        current_rates = effective_service_rates.get(service_tier, effective_rates)
        if finding := _invalid_rate_transition(f"service_tier_cost_per_1k_tokens.{service_tier}", rates, current_rates):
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
        if finding := _invalid_rate_transition("long_context_cost_per_1k_tokens", new_tier_rates, effective_tier_rates):
            return finding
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
        if finding := _invalid_rate_transition(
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
        self._persisted_snapshot_loaded = False
        self._persisted_snapshot_path: str | None = None
        self._persisted_snapshot_last_error: str | None = None

    @property
    def active_snapshot_id(self) -> str | None:
        return self._active.snapshot_id if self._active is not None else None

    def load_persisted_snapshot(self) -> bool:
        """Synchronously install the last good persisted snapshot, if present.

        Called during FastAPI lifespan before the app yields and starts serving
        traffic, so model policy/admin endpoints see the latest known catalog
        immediately after a process restart. Invalid/corrupt snapshots are
        rejected as a whole and the catalog remains gated until the refresh loop
        applies a valid snapshot.
        """
        set_model_catalog_ready(False)
        path = _model_catalog_snapshot_path()
        try:
            snapshot = _read_persisted_catalog_snapshot()
        except ModelCatalogSnapshotLoadError as exc:
            self._persisted_snapshot_loaded = False
            self._persisted_snapshot_path = str(path)
            self._persisted_snapshot_last_error = str(exc)
            safe_increment("model_catalog.snapshot_load", tags=["outcome:failed"])
            logger.warning(
                "Persisted model catalog snapshot could not be loaded; "
                f"catalog endpoints stay empty until refresh: {exc}",
                event="model_catalog.snapshot_load_failed",
                data={"path": str(path)},
            )
            return False
        if snapshot is None:
            self._persisted_snapshot_loaded = False
            self._persisted_snapshot_path = str(path)
            self._persisted_snapshot_last_error = None
            safe_increment("model_catalog.snapshot_load", tags=["outcome:miss"])
            return False

        try:
            self._apply(snapshot)
        except (KeyError, ValueError) as exc:
            self._persisted_snapshot_loaded = False
            self._persisted_snapshot_path = str(path)
            self._persisted_snapshot_last_error = str(exc)
            safe_increment("model_catalog.snapshot_load", tags=["outcome:failed"])
            logger.warning(
                f"Persisted model catalog snapshot failed registry validation; "
                f"catalog endpoints stay empty until refresh: {exc}",
                event="model_catalog.snapshot_load_failed",
                data={"path": str(path), "snapshot_id": snapshot.snapshot_id},
            )
            return False
        # A disk snapshot restores metadata for diagnostics and the next
        # refresh, but it is not evidence that LiteLLM still publishes the same
        # IDs. Keep public catalog lists gated until a live refresh succeeds.
        set_model_catalog_ready(False)
        self._previous = self._active
        self._active = snapshot
        self._persisted_snapshot_loaded = True
        self._persisted_snapshot_path = str(path)
        self._persisted_snapshot_last_error = None
        safe_increment("model_catalog.snapshot_load", tags=["outcome:success"])
        logger.info(
            f"Loaded persisted model catalog snapshot {snapshot.snapshot_id} "
            f"({len(snapshot.facts)} models covered, {len(snapshot.discovered)} discovered)",
            event="model_catalog.snapshot_loaded",
            data={
                "snapshot_id": snapshot.snapshot_id,
                "path": str(path),
                "covered": len(snapshot.facts),
                "discovered": len(snapshot.discovered),
            },
        )
        return True

    async def refresh(self) -> CatalogSnapshot:
        """Fetch, normalize, validate, and apply a new catalog snapshot.

        Raises:
            ModelCatalogDisabledError: When MODEL_CATALOG_AUTO_REFRESH is off.
            ModelCatalogRefreshError: When the primary fetch or snapshot-level
                validation fails; the previous snapshot remains available for
                diagnostics, but user-facing catalog lists are gated.
        """
        if not config_settings.MODEL_CATALOG_AUTO_REFRESH:
            raise ModelCatalogDisabledError("Model catalog auto-refresh is disabled (MODEL_CATALOG_AUTO_REFRESH)")
        async with self._refresh_lock:
            try:
                snapshot = await self._build_snapshot()
            except ModelCatalogRefreshError as exc:
                set_model_catalog_ready(False)
                safe_increment("model_catalog.refresh", tags=["outcome:failed"])
                logger.warning(
                    f"Model catalog refresh failed; keeping active snapshot {self.active_snapshot_id!r}: {exc}",
                    event="model_catalog.refresh_failed",
                    data={"active_snapshot_id": self.active_snapshot_id},
                )
                raise
            try:
                overridden = self._apply(snapshot)
            except (KeyError, ValueError) as exc:
                set_model_catalog_ready(False)
                safe_increment("model_catalog.refresh", tags=["outcome:failed"])
                logger.warning(
                    f"Model catalog snapshot failed registry validation; keeping active snapshot "
                    f"{self.active_snapshot_id!r}: {exc}",
                    event="model_catalog.refresh_failed",
                    data={"active_snapshot_id": self.active_snapshot_id},
                )
                raise ModelCatalogRefreshError(f"Model catalog snapshot failed registry validation: {exc}") from exc
            self._previous = self._active
            self._active = snapshot
            self._persist_snapshot(snapshot)
            non_blocking_findings = len(snapshot.warnings)
            safe_increment("model_catalog.refresh", tags=["outcome:success"])
            logger.info(
                f"Model catalog refreshed: snapshot {snapshot.snapshot_id} "
                f"({len(snapshot.facts)} models covered, {overridden} overridden, "
                f"{len(snapshot.discovered)} discovered, {len(snapshot.rejected)} rejected, "
                f"{non_blocking_findings} non-blocking findings)",
                event="model_catalog.refreshed",
                data={
                    "snapshot_id": snapshot.snapshot_id,
                    "covered": len(snapshot.facts),
                    "overridden": overridden,
                    "discovered": len(snapshot.discovered),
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
        target = self._previous
        previous = self._active
        self._apply(target)
        set_model_catalog_ready(False)
        self._active = target
        self._previous = previous
        self._persist_snapshot(target)
        safe_increment("model_catalog.rollback")
        logger.warning(
            f"Model catalog rolled back to snapshot {target.snapshot_id}",
            event="model_catalog.rollback",
            data={"snapshot_id": target.snapshot_id},
        )
        return True

    def clear(self) -> None:
        """Drop all snapshots and gate catalog lists (tests / kill-switch path)."""
        from framework.llm.model_registry import clear_spec_overrides

        self._active = None
        self._previous = None
        self._persisted_snapshot_loaded = False
        self._persisted_snapshot_path = None
        self._persisted_snapshot_last_error = None
        clear_spec_overrides()
        set_model_catalog_ready(False)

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
            "discovered_count": len(active.discovered) if active is not None else 0,
            "persisted_snapshot_loaded": self._persisted_snapshot_loaded,
            "persisted_snapshot_path": self._persisted_snapshot_path or str(_model_catalog_snapshot_path()),
            "persisted_snapshot_last_error": self._persisted_snapshot_last_error,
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
        static_model_ids = set(canonical_ids)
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

        discovered, discovery_rejections, discovery_warnings = _discover_litellm_models(
            raw_map,
            fetched_at=fetched_at,
            static_model_ids=static_model_ids,
        )
        available_model_ids = set(_litellm_available_model_ids(raw_map, canonical_ids, fetched_at=fetched_at)) | set(
            discovered
        )
        if openrouter_models is not None:
            openrouter_discovered, openrouter_rejections, openrouter_warnings = _discover_openrouter_models(
                openrouter_models,
                fetched_at=fetched_at,
                static_model_ids=static_model_ids,
            )
            _merge_discovered_models(
                discovered,
                discovery_rejections,
                incoming=openrouter_discovered,
                target_warnings=discovery_warnings,
            )
            discovery_rejections.extend(openrouter_rejections)
            discovery_warnings.extend(openrouter_warnings)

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

        warnings: list[dict[str, Any]] = list(discovery_warnings)
        rejected: list[dict[str, Any]] = list(discovery_rejections)
        for warning in discovery_warnings:
            logger.warning(
                f"Model catalog disabled an unproven capability for {warning['model']}: "
                f"{warning['kind']} on {warning['field']} ({warning['reason']})",
                event="model_catalog.capability_metadata_warning",
                data=warning,
            )
        final_facts: dict[str, CatalogFacts] = {}
        final_provenance = dict(provenance)
        for canonical_id, facts in normalized.items():
            code_spec = get_code_model_spec(canonical_id)
            effective_spec = get_model_spec(canonical_id)
            if effective_spec is None:
                effective_spec = code_spec
            facts, retentions = _retain_published_cache_rates(canonical_id, code_spec, facts)
            rejection = _validate_model_facts(canonical_id, effective_spec, facts)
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
            model_warnings = retentions + _collect_model_warnings(canonical_id, facts, reference_rates)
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
            discovered=discovered,
            available_model_ids=frozenset(available_model_ids),
            warnings=warnings,
            rejected=rejected,
        )

    def _persist_snapshot(self, snapshot: CatalogSnapshot) -> None:
        try:
            path = _write_persisted_catalog_snapshot(snapshot)
        except (OSError, TypeError, ValueError) as exc:
            self._persisted_snapshot_last_error = str(exc)
            safe_increment("model_catalog.snapshot_persist", tags=["outcome:failed"])
            logger.warning(
                f"Model catalog snapshot {snapshot.snapshot_id} applied but could not be persisted: {exc}",
                event="model_catalog.snapshot_persist_failed",
                data={"snapshot_id": snapshot.snapshot_id, "path": str(_model_catalog_snapshot_path())},
            )
            return
        self._persisted_snapshot_path = str(path)
        self._persisted_snapshot_last_error = None
        safe_increment("model_catalog.snapshot_persist", tags=["outcome:success"])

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
        set_catalog_model_specs(
            overrides=overrides,
            discovered=snapshot.discovered,
            available_model_ids=snapshot.available_model_ids,
            snapshot_id=snapshot.snapshot_id,
        )
        return len(overrides)


@cache
def get_model_catalog_service() -> ModelCatalogService:
    """Return the shared per-process ModelCatalogService singleton."""
    return ModelCatalogService()
