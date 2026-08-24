"""Project validated model-catalog pricing facts into LiteLLM's cost map."""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

import litellm
from litellm.utils import _invalidate_model_cost_lowercase_map

from framework.llm.model_catalog import CatalogFacts, CatalogSnapshot
from framework.llm.model_registry import exact_rate, is_provider_qualified_catalog_model_id

_RATE_FIELDS: tuple[tuple[str, str], ...] = (
    ("input", "input_cost_per_token"),
    ("output", "output_cost_per_token"),
    ("cached", "cache_read_input_token_cost"),
    ("cache_write", "cache_creation_input_token_cost"),
)
_SERVICE_TIER_SUFFIXES = {"batch": "batches", "flex": "flex", "priority": "priority"}
_MISSING = object()


@dataclass(frozen=True)
class ModelCostProjection:
    """LiteLLM registration entries plus snapshot-only provenance metadata."""

    model_cost: dict[str, dict[str, Any]]
    metadata: dict[str, Any]

    @property
    def projected_keys(self) -> tuple[str, ...]:
        return tuple(self.model_cost)


@dataclass(frozen=True)
class ModelCostInstallStatus:
    """Observable result of one projection installation/reconciliation."""

    metadata: dict[str, Any]
    added_keys: tuple[str, ...] = ()
    replaced_keys: tuple[str, ...] = ()
    unchanged_keys: tuple[str, ...] = ()
    removed_keys: tuple[str, ...] = ()
    conflicted_keys: tuple[str, ...] = ()
    managed_keys: tuple[str, ...] = ()

    @property
    def changed(self) -> bool:
        return bool(self.added_keys or self.replaced_keys or self.removed_keys)

    @property
    def has_conflicts(self) -> bool:
        return bool(self.conflicted_keys)


def _per_token_rate(value: Any, *, model_id: str, bucket: str) -> float:
    try:
        rate = exact_rate(value)
    except ValueError as exc:
        raise ValueError(f"Catalog rate {model_id!r}.{bucket} must be a finite non-negative decimal") from exc
    # LiteLLM's registry accepts floats. AgentFlow billing never reads this
    # projection, so precision is narrowed only at this routing-library edge.
    return float(rate / 1000)


def _add_rate_table(
    payload: dict[str, Any],
    rates: Mapping[str, Any],
    *,
    model_id: str,
    threshold_suffix: str | None = None,
    service_tier_suffix: str | None = None,
) -> None:
    for bucket, field_name in _RATE_FIELDS:
        if bucket not in rates or rates[bucket] is None:
            continue
        key = field_name
        if threshold_suffix is not None:
            key = f"{key}_above_{threshold_suffix}"
        if service_tier_suffix is not None:
            key = f"{key}_{service_tier_suffix}"
        payload[key] = _per_token_rate(rates[bucket], model_id=model_id, bucket=bucket)


def _threshold_suffix(threshold_tokens: int | None) -> str | None:
    if type(threshold_tokens) is not int or threshold_tokens <= 0:
        return None
    if threshold_tokens % 1000 == 0:
        return f"{threshold_tokens // 1000}k_tokens"
    return f"{threshold_tokens}_tokens"


def _validated_optional_limit(value: Any, *, field_name: str, model_id: str) -> int | None:
    if value is None:
        return None
    if type(value) is not int or value <= 0:
        raise ValueError(f"Catalog fact {model_id!r}.{field_name} must be a positive integer")
    return value


def _project_entry(
    model_id: str,
    facts: CatalogFacts,
    *,
    snapshot: CatalogSnapshot,
) -> dict[str, Any]:
    if not is_provider_qualified_catalog_model_id(model_id):
        raise ValueError(f"Catalog pricing key must be a canonical provider/model id: {model_id!r}")

    payload: dict[str, Any] = {
        "litellm_provider": model_id.split("/", 1)[0],
        "mode": "chat",
        "agentflow_cost_source": "published_rate",
        "agentflow_pricing_version": snapshot.snapshot_id,
        "agentflow_model_id": model_id,
    }
    source = snapshot.provenance.get(model_id)
    if source is not None:
        payload["agentflow_source"] = source
    _add_rate_table(payload, facts.cost_per_1k_tokens, model_id=model_id)

    threshold_suffix = _threshold_suffix(facts.long_context_token_threshold)
    if threshold_suffix is not None and facts.long_context_cost_per_1k_tokens is not None:
        _add_rate_table(
            payload,
            facts.long_context_cost_per_1k_tokens,
            model_id=model_id,
            threshold_suffix=threshold_suffix,
        )

    for service_tier, rates in (facts.service_tier_cost_per_1k_tokens or {}).items():
        service_tier_suffix = _SERVICE_TIER_SUFFIXES.get(service_tier)
        if service_tier_suffix is None:
            continue
        _add_rate_table(payload, rates, model_id=model_id, service_tier_suffix=service_tier_suffix)

    for service_tier, rates in (facts.long_context_service_tier_cost_per_1k_tokens or {}).items():
        service_tier_suffix = _SERVICE_TIER_SUFFIXES.get(service_tier)
        if threshold_suffix is None or service_tier_suffix is None:
            continue
        _add_rate_table(
            payload,
            rates,
            model_id=model_id,
            threshold_suffix=threshold_suffix,
            service_tier_suffix=service_tier_suffix,
        )

    context_window = _validated_optional_limit(facts.context_window, field_name="context_window", model_id=model_id)
    if context_window is not None:
        payload["max_input_tokens"] = context_window
    max_tokens = _validated_optional_limit(facts.max_tokens, field_name="max_tokens", model_id=model_id)
    if max_tokens is not None:
        payload["max_output_tokens"] = max_tokens
        payload["max_tokens"] = max_tokens
    return payload


def build_model_cost_projection(snapshot: CatalogSnapshot) -> ModelCostProjection:
    """Build exact-key LiteLLM entries from one validated catalog snapshot.

    A catalog entry without both base input and output rates remains available
    to AgentFlow through the canonical model catalog, but is not projected into
    LiteLLM. Registering a metadata-only entry would make downstream helpers
    look supported while still being unable to price the request.
    """
    projectable_facts: dict[str, CatalogFacts] = {
        model_id: facts
        for model_id, facts in snapshot.facts.items()
        if isinstance(facts.cost_per_1k_tokens, Mapping)
        and facts.cost_per_1k_tokens.get("input") is not None
        and facts.cost_per_1k_tokens.get("output") is not None
    }
    for model_id, spec in snapshot.discovered.items():
        rates = spec.cost_per_1k_tokens
        if not isinstance(rates, Mapping) or rates.get("input") is None or rates.get("output") is None:
            continue
        projectable_facts[model_id] = CatalogFacts(
            cost_per_1k_tokens=dict(rates),
            long_context_token_threshold=spec.long_context_token_threshold,
            long_context_cost_per_1k_tokens=spec.long_context_cost_per_1k_tokens,
            service_tier_cost_per_1k_tokens=spec.service_tier_cost_per_1k_tokens,
            long_context_service_tier_cost_per_1k_tokens=spec.long_context_service_tier_cost_per_1k_tokens,
            context_window=spec.context_window,
            max_tokens=spec.max_tokens,
        )
    model_cost = {
        model_id: _project_entry(model_id, facts, snapshot=snapshot)
        for model_id, facts in sorted(projectable_facts.items())
    }
    metadata = {
        "snapshot_id": snapshot.snapshot_id,
        "fetched_at": snapshot.fetched_at,
        "provenance": deepcopy(snapshot.provenance),
        "source_versions": deepcopy(snapshot.source_versions),
    }
    return ModelCostProjection(model_cost=model_cost, metadata=metadata)


class ModelCostProjectionInstaller:
    """Temporarily replace exact provider keys with catalog-owned entries.

    Original LiteLLM entries are restored when catalog ownership ends. If
    another writer changes an owned entry, that mutation is treated as an
    ownership conflict and is preserved instead of being overwritten or
    removed.
    """

    def __init__(self, model_cost_map: MutableMapping[str, dict[str, Any]] | None = None) -> None:
        self.model_cost_map = litellm.model_cost if model_cost_map is None else model_cost_map
        self._managed_entries: dict[str, dict[str, Any]] = {}
        self._original_entries: dict[str, dict[str, Any]] = {}
        self._conflicted_keys: set[str] = set()
        self._status: ModelCostInstallStatus | None = None

    @property
    def status(self) -> ModelCostInstallStatus | None:
        return self._status

    def install(self, projection: ModelCostProjection) -> ModelCostInstallStatus:
        projected_entries: dict[str, dict[str, Any]] = {}
        for model_id, payload in projection.model_cost.items():
            if not is_provider_qualified_catalog_model_id(model_id):
                raise ValueError(f"Catalog pricing key must be a canonical provider/model id: {model_id!r}")
            if not isinstance(payload, Mapping):
                raise ValueError(f"Catalog pricing payload for {model_id!r} must be an object")
            projected_entries[model_id] = deepcopy(dict(payload))

        added: list[str] = []
        replaced: list[str] = []
        unchanged: list[str] = []
        removed: list[str] = []
        conflicts: list[str] = []
        next_managed: dict[str, dict[str, Any]] = {}

        for model_id, previous_payload in sorted(self._managed_entries.items()):
            if model_id in projected_entries:
                continue
            current_payload = self.model_cost_map.get(model_id, _MISSING)
            if current_payload is _MISSING:
                self._original_entries.pop(model_id, None)
                continue
            if current_payload == previous_payload:
                if model_id in self._original_entries:
                    self.model_cost_map[model_id] = deepcopy(self._original_entries.pop(model_id))
                else:
                    del self.model_cost_map[model_id]
                removed.append(model_id)
            else:
                self._original_entries.pop(model_id, None)
                conflicts.append(model_id)

        self._conflicted_keys.intersection_update(projected_entries)

        for model_id in sorted(projected_entries):
            desired_payload = projected_entries[model_id]
            previous_payload = self._managed_entries.get(model_id, _MISSING)
            current_payload = self.model_cost_map.get(model_id, _MISSING)

            if model_id in self._conflicted_keys:
                if current_payload is not _MISSING:
                    conflicts.append(model_id)
                    continue
                self._conflicted_keys.remove(model_id)

            if previous_payload is not _MISSING:
                if current_payload is _MISSING:
                    self.model_cost_map[model_id] = deepcopy(desired_payload)
                    replaced.append(model_id)
                    next_managed[model_id] = desired_payload
                elif current_payload == previous_payload:
                    if current_payload == desired_payload:
                        unchanged.append(model_id)
                    else:
                        self.model_cost_map[model_id] = deepcopy(desired_payload)
                        replaced.append(model_id)
                    next_managed[model_id] = desired_payload
                else:
                    self._original_entries.pop(model_id, None)
                    self._conflicted_keys.add(model_id)
                    conflicts.append(model_id)
                continue

            if current_payload is _MISSING:
                self.model_cost_map[model_id] = deepcopy(desired_payload)
                added.append(model_id)
                next_managed[model_id] = desired_payload
            elif not isinstance(current_payload, dict):
                self._conflicted_keys.add(model_id)
                conflicts.append(model_id)
            else:
                self._original_entries[model_id] = deepcopy(current_payload)
                self.model_cost_map[model_id] = deepcopy(desired_payload)
                replaced.append(model_id)
                next_managed[model_id] = desired_payload

        self._managed_entries = next_managed
        changed = bool(added or replaced or removed)
        if changed and self.model_cost_map is litellm.model_cost:
            _invalidate_model_cost_lowercase_map()

        self._status = ModelCostInstallStatus(
            metadata=deepcopy(projection.metadata),
            added_keys=tuple(added),
            replaced_keys=tuple(replaced),
            unchanged_keys=tuple(unchanged),
            removed_keys=tuple(removed),
            conflicted_keys=tuple(sorted(set(conflicts))),
            managed_keys=tuple(sorted(next_managed)),
        )
        return self._status


_default_installer: ModelCostProjectionInstaller | None = None


def install_model_cost_projection(
    projection: ModelCostProjection,
    *,
    model_cost_map: MutableMapping[str, dict[str, Any]] | None = None,
) -> ModelCostInstallStatus:
    """Install a projection into LiteLLM and return an inspectable status."""
    global _default_installer
    target_map = litellm.model_cost if model_cost_map is None else model_cost_map
    if _default_installer is None or _default_installer.model_cost_map is not target_map:
        _default_installer = ModelCostProjectionInstaller(target_map)
    return _default_installer.install(projection)


def clear_model_cost_projection(
    *,
    model_cost_map: MutableMapping[str, dict[str, Any]] | None = None,
) -> ModelCostInstallStatus | None:
    """Remove entries still owned by the default installer.

    External writes are preserved by the same conflict rule used during normal
    refreshes. This is primarily used for test teardown and kill-switches.
    """
    target_map = litellm.model_cost if model_cost_map is None else model_cost_map
    if _default_installer is None or _default_installer.model_cost_map is not target_map:
        return None
    return _default_installer.install(ModelCostProjection(model_cost={}, metadata={"cleared": True}))


__all__ = [
    "ModelCostInstallStatus",
    "ModelCostProjection",
    "ModelCostProjectionInstaller",
    "build_model_cost_projection",
    "clear_model_cost_projection",
    "install_model_cost_projection",
]
