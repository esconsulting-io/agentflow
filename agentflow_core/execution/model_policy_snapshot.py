"""Immutable model restrictions captured for queued execution."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator

from agentflow_core.context.tool_context import current_auth_principal
from agentflow_core.identity.principal import AuthenticatedPrincipal


@dataclass(frozen=True, slots=True)
class RuntimeModelPolicyOverlay:
    """Model availability restrictions detached from an authenticated principal."""

    allowed_models: frozenset[str] | None = None
    disabled_providers: frozenset[str] | None = None
    disabled_models: frozenset[str] | None = None

    @classmethod
    def from_payload(cls, payload: Any) -> RuntimeModelPolicyOverlay | None:
        if payload is None:
            return None
        if not isinstance(payload, Mapping):
            raise ValueError("model_policy_overlay must be an object or null")
        expected = {"allowed_models", "disabled_providers", "disabled_models"}
        if any(not isinstance(key, str) for key in payload):
            raise ValueError("model_policy_overlay field names must be strings")
        unknown = sorted(set(payload) - expected)
        missing = sorted(expected - set(payload))
        if unknown:
            raise ValueError(f"Unexpected model_policy_overlay fields: {', '.join(unknown)}")
        if missing:
            raise ValueError(f"Missing model_policy_overlay fields: {', '.join(missing)}")
        return cls(
            allowed_models=_strict_string_set(payload["allowed_models"], "allowed_models"),
            disabled_providers=_strict_string_set(payload["disabled_providers"], "disabled_providers"),
            disabled_models=_strict_string_set(payload["disabled_models"], "disabled_models"),
        )

    def to_payload(self) -> dict[str, list[str] | None]:
        return {
            "allowed_models": sorted(self.allowed_models) if self.allowed_models is not None else None,
            "disabled_providers": sorted(self.disabled_providers) if self.disabled_providers is not None else None,
            "disabled_models": sorted(self.disabled_models) if self.disabled_models is not None else None,
        }


def combine_runtime_model_policy_overlays(
    *overlays: RuntimeModelPolicyOverlay | None,
) -> RuntimeModelPolicyOverlay | None:
    present = [overlay for overlay in overlays if overlay is not None]
    if not present:
        return None

    allowed = [overlay.allowed_models for overlay in present if overlay.allowed_models is not None]
    disabled_providers = frozenset().union(
        *(overlay.disabled_providers for overlay in present if overlay.disabled_providers is not None)
    )
    disabled_models = frozenset().union(
        *(overlay.disabled_models for overlay in present if overlay.disabled_models is not None)
    )
    return RuntimeModelPolicyOverlay(
        allowed_models=frozenset.intersection(*allowed) if allowed else None,
        disabled_providers=disabled_providers if any(item.disabled_providers is not None for item in present) else None,
        disabled_models=disabled_models if any(item.disabled_models is not None for item in present) else None,
    )


def require_runtime_model_policy_overlay(
    payload: Mapping[str, Any],
    *,
    owner: str,
) -> RuntimeModelPolicyOverlay | None:
    if "model_policy_overlay" not in payload:
        raise ValueError(f"{owner} is missing model_policy_overlay; legacy queued work cannot run safely")
    return RuntimeModelPolicyOverlay.from_payload(payload["model_policy_overlay"])


@contextmanager
def runtime_model_policy_overlay_scope(
    overlay: RuntimeModelPolicyOverlay | None,
    *,
    principal: AuthenticatedPrincipal | None = None,
) -> Iterator[None]:
    """Bind a model-only projection to the established authenticated-principal context."""
    if overlay is None:
        yield
        return

    active_principal = principal if principal is not None else current_auth_principal.get()
    if active_principal is None:
        raise ValueError("A model policy overlay requires an authenticated or internal proxy principal")
    existing = RuntimeModelPolicyOverlay.from_payload(active_principal.runtime_model_policy_overlay)
    combined = combine_runtime_model_policy_overlays(existing, overlay)
    projected = active_principal.model_copy(
        update={"runtime_model_policy_overlay": combined.to_payload() if combined is not None else None}
    )
    token = current_auth_principal.set(projected)
    try:
        yield
    finally:
        current_auth_principal.reset(token)


def _strict_string_set(value: Any, field_name: str) -> frozenset[str] | None:
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError(f"model_policy_overlay.{field_name} must be a list of strings or null")
    members: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item:
            raise ValueError(f"model_policy_overlay.{field_name}[{index}] must be a non-empty string")
        if item != item.strip():
            raise ValueError(f"model_policy_overlay.{field_name}[{index}] cannot include surrounding whitespace")
        members.append(item)
    if len(members) != len(set(members)):
        raise ValueError(f"model_policy_overlay.{field_name} cannot contain duplicates")
    return frozenset(members)
