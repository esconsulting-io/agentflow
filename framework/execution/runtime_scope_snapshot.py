"""Immutable runtime scope context captured for queued user work."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from framework.identity.principal import AuthenticatedPrincipal


@dataclass(frozen=True, slots=True)
class RuntimeScopeSnapshot:
    """The non-credential scope context needed to reconstruct a queued proxy principal."""

    runtime_provider: str | None
    runtime_scope_path: tuple[dict[str, Any], ...]
    runtime_effective_config: dict[str, Any]
    runtime_context: dict[str, Any]

    @classmethod
    def capture(cls, principal: AuthenticatedPrincipal | None) -> RuntimeScopeSnapshot | None:
        if principal is None:
            return None
        provider = principal.runtime_provider
        from framework.execution.runtime_partition import (  # noqa: PLC0415  # LAYER-1: cycle via framework.execution.runtime_partition
            verified_scope_path,
        )

        selected_path = verified_scope_path(principal)
        scope_path = tuple(
            {"provider": ref.provider, "scopeType": ref.scope_type, "scopeId": ref.scope_id} for ref in selected_path
        )
        if scope_path:
            provider = selected_path[0].provider
        return cls(
            runtime_provider=provider,
            runtime_scope_path=tuple(deepcopy(scope_path)),
            runtime_effective_config=deepcopy(principal.runtime_effective_config),
            runtime_context=deepcopy(principal.runtime_context),
        )

    @classmethod
    def from_payload(cls, payload: Any) -> RuntimeScopeSnapshot | None:
        if payload is None:
            return None
        if not isinstance(payload, Mapping):
            raise ValueError("runtime_scope_snapshot must be an object or null")
        expected = {"runtime_provider", "runtime_scope_path", "runtime_effective_config", "runtime_context"}
        if any(not isinstance(key, str) for key in payload):
            raise ValueError("runtime_scope_snapshot field names must be strings")
        unknown = sorted(set(payload) - expected)
        missing = sorted(expected - set(payload))
        if unknown:
            raise ValueError(f"Unexpected runtime_scope_snapshot fields: {', '.join(unknown)}")
        if missing:
            raise ValueError(f"Missing runtime_scope_snapshot fields: {', '.join(missing)}")

        provider = payload["runtime_provider"]
        if provider is not None and (not isinstance(provider, str) or not provider or provider != provider.strip()):
            raise ValueError("runtime_scope_snapshot.runtime_provider must be a non-empty exact string or null")
        raw_path = payload["runtime_scope_path"]
        if not isinstance(raw_path, list):
            raise ValueError("runtime_scope_snapshot.runtime_scope_path must be a list")
        path: list[dict[str, Any]] = []
        for index, segment in enumerate(raw_path):
            if not isinstance(segment, Mapping) or set(segment) != {"provider", "scopeType", "scopeId"}:
                raise ValueError(f"runtime_scope_snapshot.runtime_scope_path[{index}] must be an exact scope reference")
            if any(
                not isinstance(segment[key], str) or not segment[key] or segment[key] != segment[key].strip()
                for key in ("provider", "scopeType", "scopeId")
            ):
                raise ValueError(f"runtime_scope_snapshot.runtime_scope_path[{index}] values must be exact strings")
            path.append(dict(segment))
        if len(path) > 32:
            raise ValueError("runtime_scope_snapshot.runtime_scope_path exceeds the maximum depth")
        if path and any(segment["provider"] != provider for segment in path):
            raise ValueError("runtime_scope_snapshot.runtime_provider must match the scope path provider")

        effective_config = payload["runtime_effective_config"]
        runtime_context = payload["runtime_context"]
        if not isinstance(effective_config, Mapping) or not isinstance(runtime_context, Mapping):
            raise ValueError("runtime_scope_snapshot configs must be objects")
        return cls(
            runtime_provider=provider,
            runtime_scope_path=tuple(dict(segment) for segment in path),
            runtime_effective_config=deepcopy(dict(effective_config)),
            runtime_context=deepcopy(dict(runtime_context)),
        )

    def to_payload(self) -> dict[str, Any]:
        return {
            "runtime_provider": self.runtime_provider,
            "runtime_scope_path": deepcopy(list(self.runtime_scope_path)),
            "runtime_effective_config": deepcopy(self.runtime_effective_config),
            "runtime_context": deepcopy(self.runtime_context),
        }

    def principal_updates(self) -> dict[str, Any]:
        return self.to_payload() | {"runtime_scope_path": tuple(deepcopy(self.runtime_scope_path))}


def require_runtime_scope_snapshot(payload: Mapping[str, Any], *, owner: str) -> RuntimeScopeSnapshot | None:
    if "runtime_scope_snapshot" not in payload:
        raise ValueError(f"{owner} is missing runtime_scope_snapshot; legacy queued work cannot run safely")
    return RuntimeScopeSnapshot.from_payload(payload["runtime_scope_snapshot"])


def capture_current_runtime_scope_snapshot() -> RuntimeScopeSnapshot | None:
    """Capture the authenticated request or inherited worker scope for a new queued job."""
    from framework.context.tool_context import (  # noqa: PLC0415  # LAYER-1: cycle via framework.context.tool_context
        get_auth_principal,
    )

    return RuntimeScopeSnapshot.capture(get_auth_principal())
