"""Tool integration dependency metadata and non-secret availability helpers."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, TypeAlias, cast

from framework.integrations.custom_api_identity import is_custom_api_reference
from framework.provider_catalog.integrations import INTEGRATION_SPECS, integration_providers_for_capability

if TYPE_CHECKING:
    from framework.connections.requirements import Connection

ToolIntegrationDependencyVisibility: TypeAlias = Literal["catalog", "runtime"]
TOOL_INTEGRATION_DEPENDENCY_VISIBILITY_CATALOG: ToolIntegrationDependencyVisibility = "catalog"
TOOL_INTEGRATION_DEPENDENCY_VISIBILITY_RUNTIME: ToolIntegrationDependencyVisibility = "runtime"
TOOL_INTEGRATION_DEPENDENCY_VISIBILITIES = frozenset(
    {
        TOOL_INTEGRATION_DEPENDENCY_VISIBILITY_CATALOG,
        TOOL_INTEGRATION_DEPENDENCY_VISIBILITY_RUNTIME,
    }
)

IntegrationDependencyFieldSource: TypeAlias = Literal["tenant", "platform", "default", "shared", "none"]
IntegrationDependencySource: TypeAlias = Literal["tenant", "platform", "default", "shared", "mixed", "none"]


@dataclass(frozen=True, slots=True)
class ToolIntegrationDependency:
    """A provider connection a tool can use at runtime.

    ``provider_id`` is the first-party integration id, not an individual secret
    field id. For example, Reddit's client id, client secret, and user-agent
    fields are represented as one ``provider_id="reddit"`` dependency. A
    dependency without ``provider_id`` names only a ``capability``: any one
    configured integration whose manifest declares that capability satisfies it. A capability on a dependency whose
    ``provider_id`` names a registered manifest must be one that manifest declares.
    """

    provider_id: str | None
    required: bool = True
    capability: str | None = None
    visibility: ToolIntegrationDependencyVisibility = TOOL_INTEGRATION_DEPENDENCY_VISIBILITY_CATALOG

    def __post_init__(self) -> None:
        if self.capability is not None:
            if not isinstance(self.capability, str) or not self.capability:
                raise ValueError("integration dependency capability must be a non-empty string when provided")
            if self.capability != self.capability.strip():
                raise ValueError("integration dependency capability must not contain surrounding whitespace")
        if self.provider_id is None:
            if self.capability is None:
                raise ValueError("integration dependency requires a provider_id or a capability")
            if not integration_providers_for_capability(self.capability):
                raise ValueError(f"No integration declares capability {self.capability!r}")
        else:
            if not isinstance(self.provider_id, str) or not self.provider_id:
                raise ValueError("integration dependency provider_id must be a non-empty string")
            if self.provider_id != self.provider_id.strip():
                raise ValueError("integration dependency provider_id must not contain surrounding whitespace")
            if self.provider_id not in INTEGRATION_SPECS and not is_custom_api_reference(self.provider_id):
                supported = ", ".join(sorted(INTEGRATION_SPECS))
                raise ValueError(
                    f"Unsupported integration dependency provider_id {self.provider_id!r}. "
                    f"Supported integrations: {supported}"
                )
            spec = INTEGRATION_SPECS.get(self.provider_id)
            if spec is not None and self.capability is not None and self.capability not in spec.capabilities:
                raise ValueError(
                    f"Integration {self.provider_id!r} does not declare capability {self.capability!r}. "
                    f"Declared capabilities: {', '.join(spec.capabilities)}"
                )
        if not isinstance(self.required, bool):
            raise TypeError("integration dependency required must be a boolean")
        if self.visibility not in TOOL_INTEGRATION_DEPENDENCY_VISIBILITIES:
            allowed = ", ".join(sorted(TOOL_INTEGRATION_DEPENDENCY_VISIBILITIES))
            raise ValueError(f"integration dependency visibility must be one of: {allowed}")

    @property
    def catalog_visible(self) -> bool:
        return self.visibility == TOOL_INTEGRATION_DEPENDENCY_VISIBILITY_CATALOG

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "provider_id": self.provider_id,
            "required": self.required,
            "visibility": self.visibility,
        }
        if self.capability is not None:
            payload["capability"] = self.capability
        return payload


ToolIntegrationDependencyInput: TypeAlias = ToolIntegrationDependency | dict[str, Any]


@dataclass(frozen=True, slots=True)
class ToolIntegrationDependencyFieldAvailability:
    """Non-secret configuration state for one credential field."""

    field_id: str
    required: bool
    configured: bool
    source: IntegrationDependencyFieldSource

    def to_dict(self) -> dict[str, Any]:
        return {
            "field_id": self.field_id,
            "required": self.required,
            "configured": self.configured,
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class ToolIntegrationDependencyAvailability:
    """Non-secret availability for one tool dependency.

    ``provider_id`` and ``display_name`` are null for a capability dependency, which any integration declaring the
    capability satisfies. ``display_name`` is also null for a custom API reference this tenant does not define.
    """

    provider_id: str | None
    display_name: str | None
    required: bool
    capability: str | None
    visibility: ToolIntegrationDependencyVisibility
    configured: bool
    available: bool
    source: IntegrationDependencySource
    missing_fields: tuple[str, ...]
    fields: tuple[ToolIntegrationDependencyFieldAvailability, ...]
    missing_capabilities: tuple[str, ...] = ()
    reason_code: str | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "provider_id": self.provider_id,
            "display_name": self.display_name,
            "required": self.required,
            "visibility": self.visibility,
            "configured": self.configured,
            "available": self.available,
            "source": self.source,
            "missing_fields": list(self.missing_fields),
            "missing_capabilities": list(self.missing_capabilities),
            "fields": [field.to_dict() for field in self.fields],
        }
        if self.capability is not None:
            payload["capability"] = self.capability
        if self.reason_code is not None:
            payload["reason_code"] = self.reason_code
        if self.reason is not None:
            payload["reason"] = self.reason
        return payload


@dataclass(frozen=True, slots=True)
class ToolIntegrationAvailability:
    """Non-secret availability for all dependencies declared by one tool."""

    tool_name: str
    dependencies: tuple[ToolIntegrationDependencyAvailability, ...]

    @property
    def available(self) -> bool:
        return all(dependency.available for dependency in self.dependencies)

    @property
    def missing_required_provider_ids(self) -> tuple[str, ...]:
        return tuple(
            dependency.provider_id
            for dependency in self.dependencies
            if dependency.required and not dependency.configured and dependency.provider_id is not None
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool_name": self.tool_name,
            "available": self.available,
            "missing_required_provider_ids": list(self.missing_required_provider_ids),
            "dependencies": [dependency.to_dict() for dependency in self.dependencies],
        }


def normalize_tool_integration_dependencies(
    dependencies: Sequence[ToolIntegrationDependencyInput] | None,
    *,
    owner_label: str,
) -> tuple[ToolIntegrationDependency, ...]:
    """Validate and freeze dependency metadata for a tool or persisted row."""
    if dependencies is None:
        return ()
    if isinstance(dependencies, (str, bytes)) or not isinstance(dependencies, Sequence):
        raise TypeError(f"{owner_label} integration_dependencies must be a sequence")

    normalized: list[ToolIntegrationDependency] = []
    seen: set[tuple[str | None, str | None, ToolIntegrationDependencyVisibility]] = set()
    for raw_dependency in dependencies:
        dependency = _normalize_dependency(raw_dependency, owner_label=owner_label)
        dedupe_key = (dependency.provider_id, dependency.capability, dependency.visibility)
        if dedupe_key in seen:
            raise ValueError(
                f"{owner_label} declares duplicate integration dependency for "
                f"{dependency.provider_id!r}/{dependency.capability or '*'}"
            )
        seen.add(dedupe_key)
        normalized.append(dependency)
    return tuple(normalized)


def workspace_connection_dependencies(requirements: Iterable[Connection]) -> tuple[ToolIntegrationDependency, ...]:
    """The integration dependencies a tool's ``owner="workspace"`` requirements express, one per capability.

    They feed the same catalog, availability and Integrations-page projections as declared dependencies.
    """
    return tuple(
        ToolIntegrationDependency(provider_id=requirement.provider, capability=capability)
        for requirement in requirements
        if requirement.owner == "workspace"
        for capability in requirement.capabilities
    )


def catalog_visible_integration_dependencies(
    dependencies: Iterable[ToolIntegrationDependency],
) -> tuple[ToolIntegrationDependency, ...]:
    return tuple(dependency for dependency in dependencies if dependency.catalog_visible)


def integration_dependencies_to_dicts(
    dependencies: Iterable[ToolIntegrationDependency],
    *,
    include_runtime_only: bool = False,
) -> list[dict[str, Any]]:
    visible_dependencies = (
        tuple(dependencies) if include_runtime_only else catalog_visible_integration_dependencies(dependencies)
    )
    return [dependency.to_dict() for dependency in visible_dependencies]


def _normalize_dependency(
    raw_dependency: ToolIntegrationDependencyInput, *, owner_label: str
) -> ToolIntegrationDependency:
    if isinstance(raw_dependency, ToolIntegrationDependency):
        return raw_dependency
    if not isinstance(raw_dependency, dict):
        raise TypeError(f"{owner_label} integration dependency entries must be objects")

    allowed_keys = {"provider_id", "required", "capability", "visibility"}
    extra_keys = sorted(set(raw_dependency) - allowed_keys)
    if extra_keys:
        raise ValueError(f"{owner_label} integration dependency has unsupported keys: {extra_keys}")
    if "provider_id" not in raw_dependency and "capability" not in raw_dependency:
        raise ValueError(f"{owner_label} integration dependency requires provider_id or capability")

    visibility = raw_dependency.get("visibility", TOOL_INTEGRATION_DEPENDENCY_VISIBILITY_CATALOG)
    if visibility not in TOOL_INTEGRATION_DEPENDENCY_VISIBILITIES:
        allowed = ", ".join(sorted(TOOL_INTEGRATION_DEPENDENCY_VISIBILITIES))
        raise ValueError(f"{owner_label} integration dependency visibility must be one of: {allowed}")

    return ToolIntegrationDependency(
        provider_id=cast(str | None, raw_dependency.get("provider_id")),
        required=raw_dependency.get("required", True),
        capability=cast(str | None, raw_dependency.get("capability")),
        visibility=cast(ToolIntegrationDependencyVisibility, visibility),
    )
