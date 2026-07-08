"""Tool integration dependency metadata and non-secret availability helpers."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol, TypeAlias, cast

from framework.services.tenant_external_api_key_service import (
    INTEGRATION_SPECS,
    IntegrationStatus,
    get_tenant_external_api_key_service,
)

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
    fields are represented as one ``provider_id="reddit"`` dependency.
    """

    provider_id: str
    required: bool = True
    capability: str | None = None
    visibility: ToolIntegrationDependencyVisibility = TOOL_INTEGRATION_DEPENDENCY_VISIBILITY_CATALOG

    def __post_init__(self) -> None:
        if not isinstance(self.provider_id, str) or not self.provider_id:
            raise ValueError("integration dependency provider_id must be a non-empty string")
        if self.provider_id != self.provider_id.strip():
            raise ValueError("integration dependency provider_id must not contain surrounding whitespace")
        if self.provider_id not in INTEGRATION_SPECS:
            supported = ", ".join(sorted(INTEGRATION_SPECS))
            raise ValueError(
                f"Unsupported integration dependency provider_id {self.provider_id!r}. "
                f"Supported integrations: {supported}"
            )
        if not isinstance(self.required, bool):
            raise TypeError("integration dependency required must be a boolean")
        if self.capability is not None:
            if not isinstance(self.capability, str) or not self.capability:
                raise ValueError("integration dependency capability must be a non-empty string when provided")
            if self.capability != self.capability.strip():
                raise ValueError("integration dependency capability must not contain surrounding whitespace")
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
    """Non-secret availability for one tool dependency."""

    provider_id: str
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
            if dependency.required and not dependency.configured
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool_name": self.tool_name,
            "available": self.available,
            "missing_required_provider_ids": list(self.missing_required_provider_ids),
            "dependencies": [dependency.to_dict() for dependency in self.dependencies],
        }


class IntegrationStatusService(Protocol):
    async def list_integration_status(self, tenant_id: str | None) -> list[IntegrationStatus]: ...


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
    seen: set[tuple[str, str | None, ToolIntegrationDependencyVisibility]] = set()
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


def catalog_visible_integration_dependencies(
    dependencies: Iterable[ToolIntegrationDependency],
) -> tuple[ToolIntegrationDependency, ...]:
    return tuple(dependency for dependency in dependencies if dependency.catalog_visible)


def integration_dependencies_to_dicts(
    dependencies: Iterable[ToolIntegrationDependency] | None,
    *,
    include_runtime_only: bool = False,
) -> list[dict[str, Any]]:
    if dependencies is None or isinstance(dependencies, (str, bytes)) or not isinstance(dependencies, Iterable):
        return []
    try:
        normalized_dependencies = tuple(dependencies)
    except TypeError:
        return []
    if not all(isinstance(dependency, ToolIntegrationDependency) for dependency in normalized_dependencies):
        return []
    visible_dependencies = (
        normalized_dependencies
        if include_runtime_only
        else catalog_visible_integration_dependencies(normalized_dependencies)
    )
    return [dependency.to_dict() for dependency in visible_dependencies]


async def resolve_tool_integration_availability(
    tool: Any,
    tenant_id: str | None = None,
    *,
    include_runtime_only: bool = True,
    service: IntegrationStatusService | None = None,
) -> ToolIntegrationAvailability:
    """Resolve a tool's declared integration dependencies without returning secrets."""
    tool_name = getattr(tool, "name", None)
    if not isinstance(tool_name, str) or not tool_name:
        raise ValueError("tool must expose a non-empty name")

    dependencies = normalize_tool_integration_dependencies(
        getattr(tool, "integration_dependencies", ()),
        owner_label=f"Tool {tool_name!r}",
    )
    if not include_runtime_only:
        dependencies = catalog_visible_integration_dependencies(dependencies)
    if not dependencies:
        return ToolIntegrationAvailability(tool_name=tool_name, dependencies=())

    status_service = service or get_tenant_external_api_key_service()
    statuses = await status_service.list_integration_status(tenant_id)
    statuses_by_provider = {status.integration_id: status for status in statuses}
    availability = tuple(_dependency_availability(dependency, statuses_by_provider) for dependency in dependencies)
    return ToolIntegrationAvailability(tool_name=tool_name, dependencies=availability)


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
    if "provider_id" not in raw_dependency:
        raise ValueError(f"{owner_label} integration dependency requires provider_id")

    visibility = raw_dependency.get("visibility", TOOL_INTEGRATION_DEPENDENCY_VISIBILITY_CATALOG)
    if visibility not in TOOL_INTEGRATION_DEPENDENCY_VISIBILITIES:
        allowed = ", ".join(sorted(TOOL_INTEGRATION_DEPENDENCY_VISIBILITIES))
        raise ValueError(f"{owner_label} integration dependency visibility must be one of: {allowed}")

    return ToolIntegrationDependency(
        provider_id=cast(str, raw_dependency["provider_id"]),
        required=raw_dependency.get("required", True),
        capability=cast(str | None, raw_dependency.get("capability")),
        visibility=cast(ToolIntegrationDependencyVisibility, visibility),
    )


def _dependency_availability(
    dependency: ToolIntegrationDependency,
    statuses_by_provider: dict[str, IntegrationStatus],
) -> ToolIntegrationDependencyAvailability:
    status = statuses_by_provider.get(dependency.provider_id)
    spec = INTEGRATION_SPECS[dependency.provider_id]
    status_fields = {field.field_id: field for field in status.fields} if status is not None else {}

    field_availability: list[ToolIntegrationDependencyFieldAvailability] = []
    missing_required_fields: list[str] = []
    resolved_sources: set[IntegrationDependencyFieldSource] = set()
    credential_configured = False

    for field in spec.fields:
        field_status = status_fields.get(field.field_id)
        source = _field_source(field_status, has_default=field.default is not None)
        configured = source != "none"
        if source in {"tenant", "platform"}:
            credential_configured = True
        if configured:
            resolved_sources.add(source)
        if field.required and not configured:
            missing_required_fields.append(field.field_id)
        field_availability.append(
            ToolIntegrationDependencyFieldAvailability(
                field_id=field.field_id,
                required=field.required,
                configured=configured,
                source=source,
            )
        )

    required_fields_configured = not missing_required_fields
    configured = required_fields_configured and credential_configured
    available = configured or not dependency.required
    source = _rollup_source(resolved_sources if credential_configured else set())
    return ToolIntegrationDependencyAvailability(
        provider_id=dependency.provider_id,
        required=dependency.required,
        capability=dependency.capability,
        visibility=dependency.visibility,
        configured=configured,
        available=available,
        source=source,
        missing_fields=tuple(missing_required_fields),
        fields=tuple(field_availability),
    )


def _field_source(field_status: Any, *, has_default: bool) -> IntegrationDependencyFieldSource:
    if field_status is not None:
        if field_status.tenant_configured:
            return "tenant"
        if field_status.platform_configured:
            return "platform"
    if has_default:
        return "default"
    return "none"


def _rollup_source(sources: set[IntegrationDependencyFieldSource]) -> IntegrationDependencySource:
    active = {source for source in sources if source != "none"}
    if not active:
        return "none"
    if len(active) == 1:
        return cast(IntegrationDependencySource, next(iter(active)))
    return "mixed"
