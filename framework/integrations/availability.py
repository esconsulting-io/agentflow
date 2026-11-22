"""Tenant-scoped integration availability helpers."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Protocol, TypeVar, cast

from config.settings import AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED
from framework.context.tool_context import ensure_request_cache, get_auth_principal, get_effective_user_subject
from framework.database.connection import get_current_tenant
from framework.evals.context import active_eval_attempt, active_eval_tool_catalog
from framework.exceptions import ToolError
from framework.identity.principal import AuthenticatedPrincipal
from framework.integrations.custom_api_identity import is_custom_api_reference
from framework.integrations.manifests import integration_error_details, integration_providers_for_capability
from framework.integrations.tool_dependencies import (
    IntegrationDependencyMode,
    IntegrationToolDependency,
    get_tool_integration_dependencies,
)
from framework.services.tenant_external_api_key_service import (
    INTEGRATION_SPECS,
    IntegrationStatus,
    get_tenant_external_api_key_service,
    resolve_external_api_key,
)
from framework.tools.integration_dependencies import (
    TOOL_INTEGRATION_DEPENDENCY_VISIBILITY_RUNTIME,
    IntegrationDependencySource,
    ToolIntegrationAvailability,
    ToolIntegrationDependency,
    ToolIntegrationDependencyAvailability,
    catalog_visible_integration_dependencies,
    normalize_tool_integration_dependencies,
)

if TYPE_CHECKING:
    from framework.integrations.custom_api_service import CustomApiIntegrationRecord
    from framework.services.slack_integration_service import SlackIntegrationAvailabilitySnapshot


class _NamedTool(Protocol):
    name: str


_NamedToolT = TypeVar("_NamedToolT", bound=_NamedTool)
_AvailabilityT = TypeVar("_AvailabilityT")
IntegrationDependencyKey = tuple[str | None, str | None]
_REQUEST_CACHE_AVAILABILITY_TASKS_KEY = "integration_availability_tasks"


@dataclass(frozen=True)
class IntegrationAvailability:
    integration_id: str
    configured: bool
    source: str
    status: str
    reason: str | None = None


@dataclass
class _RequestCachedResolution:
    task: asyncio.Future[object]
    waiters: int = 0


@dataclass(frozen=True)
class ToolIntegrationAvailabilitySnapshot:
    """Request-scoped integration state shared across tool response construction."""

    dependencies_by_tool_name: dict[str, tuple[ToolIntegrationDependency, ...]]
    availability_by_dependency: dict[IntegrationDependencyKey, ToolIntegrationDependencyAvailability]
    errors_by_dependency: dict[IntegrationDependencyKey, Exception]
    errors_by_tool_name: dict[str, Exception]

    def for_tool(self, tool_name: str) -> ToolIntegrationAvailability:
        """Project deduplicated provider/capability state onto one tool's dependency contract."""
        tool_error = self.errors_by_tool_name.get(tool_name)
        if tool_error is not None:
            raise tool_error

        dependencies = self.dependencies_by_tool_name.get(tool_name, ())
        projected_dependencies: list[ToolIntegrationDependencyAvailability] = []
        for dependency in dependencies:
            dependency_key = _integration_dependency_key(dependency)
            dependency_error = self.errors_by_dependency.get(dependency_key)
            if dependency_error is not None:
                raise dependency_error
            projected_dependencies.append(
                _project_dependency_availability(self.availability_by_dependency[dependency_key], dependency)
            )
        return ToolIntegrationAvailability(tool_name=tool_name, dependencies=tuple(projected_dependencies))


IntegrationAvailabilityResolver = Callable[[str | None], Awaitable[IntegrationAvailability]]
IntegrationDependencyAvailabilityResolver = Callable[
    [str | None, ToolIntegrationDependency, AuthenticatedPrincipal | None],
    Awaitable[ToolIntegrationDependencyAvailability],
]
_CUSTOM_AVAILABILITY_RESOLVERS: dict[str, IntegrationAvailabilityResolver] = {}
_CUSTOM_DEPENDENCY_AVAILABILITY_RESOLVERS: dict[str, IntegrationDependencyAvailabilityResolver] = {}


async def resolve_request_cached_integration_availability(
    key: tuple[str, ...],
    resolver: Callable[[], Awaitable[_AvailabilityT]],
) -> _AvailabilityT:
    """Share an owned availability lookup within the current request, including cancellation-safe in-flight work.

    Extension keys must start with their owner namespace and include the exact
    tenant and canonical requester when availability depends on that requester.
    """
    binding = active_eval_attempt()
    if binding is not None:
        key = (
            binding.request.eval_environment,
            binding.resources.lease_id,
            str(binding.resources.generation),
            *key,
        )
    request_cache = ensure_request_cache()
    tasks = cast(
        dict[tuple[str, ...], _RequestCachedResolution],
        request_cache.setdefault(_REQUEST_CACHE_AVAILABILITY_TASKS_KEY, {}),
    )
    resolution = tasks.get(key)
    if resolution is None:
        resolution = _RequestCachedResolution(task=asyncio.ensure_future(resolver()))
        tasks[key] = resolution
    resolution.waiters += 1
    try:
        return cast(_AvailabilityT, await asyncio.shield(resolution.task))
    except BaseException:
        if resolution.task.done() and tasks.get(key) is resolution:
            tasks.pop(key, None)
        raise
    finally:
        resolution.waiters -= 1
        if resolution.waiters == 0 and not resolution.task.done():
            resolution.task.cancel()
            if tasks.get(key) is resolution:
                tasks.pop(key, None)


def register_integration_availability_resolver(
    integration_id: str,
    resolver: IntegrationAvailabilityResolver,
    *,
    dependency_resolver: IntegrationDependencyAvailabilityResolver | None = None,
) -> None:
    """Register the owning integration resolver and, optionally, capability-specific availability.

    A dependency resolver is authoritative even when unavailable: another credential
    source (such as a native bot installation) cannot satisfy the owner's user connection.
    """
    if integration_id not in INTEGRATION_SPECS:
        raise ValueError(f"Unknown integration id {integration_id!r}.")
    if not callable(resolver):
        raise TypeError("integration availability resolver must be callable")
    if dependency_resolver is not None and not callable(dependency_resolver):
        raise TypeError("integration dependency availability resolver must be callable")
    _CUSTOM_AVAILABILITY_RESOLVERS[integration_id] = resolver
    if dependency_resolver is not None:
        _CUSTOM_DEPENDENCY_AVAILABILITY_RESOLVERS[integration_id] = dependency_resolver
    else:
        _CUSTOM_DEPENDENCY_AVAILABILITY_RESOLVERS.pop(integration_id, None)


def clear_integration_availability_resolvers() -> None:
    """Clear custom availability resolvers. Intended for isolated unit tests."""
    _CUSTOM_AVAILABILITY_RESOLVERS.clear()
    _CUSTOM_DEPENDENCY_AVAILABILITY_RESOLVERS.clear()


def _status_source(status: IntegrationStatus) -> str:
    if any(field.tenant_configured for field in status.fields):
        return "tenant"
    spec = INTEGRATION_SPECS[status.integration_id]
    fields_by_id = {field.field_id: field for field in status.fields}
    if spec.fields and all(
        (fields_by_id.get(spec_field.field_id) and fields_by_id[spec_field.field_id].platform_configured)
        or spec_field.default is not None
        for spec_field in spec.fields
    ):
        return "platform"
    return "none"


def _status_configured(status: IntegrationStatus) -> bool:
    spec = INTEGRATION_SPECS[status.integration_id]
    fields_by_id = {field.field_id: field for field in status.fields}
    for spec_field in spec.fields:
        field_status = fields_by_id.get(spec_field.field_id)
        if field_status is None:
            return False
        if field_status.tenant_configured or field_status.platform_configured or spec_field.default is not None:
            continue
        return False
    return True


async def get_integration_availability(
    integration_id: str,
    *,
    tenant_id: str | None = None,
) -> IntegrationAvailability:
    """Return effective credential availability for one integration.

    Probe status is deliberately not a hard gate: a configured integration can
    have a stale/transient error while credentials still resolve.
    """
    if integration_id not in INTEGRATION_SPECS and not is_custom_api_reference(integration_id):
        raise ValueError(f"Unknown integration id {integration_id!r}.")
    effective_tenant_id = tenant_id if tenant_id is not None else get_current_tenant()
    principal = get_auth_principal()
    return await resolve_request_cached_integration_availability(
        ("integration", effective_tenant_id or "", principal.user_id if principal else "", integration_id),
        lambda: _resolve_integration_availability(integration_id, effective_tenant_id),
    )


async def _resolve_integration_availability(
    integration_id: str,
    tenant_id: str | None,
) -> IntegrationAvailability:
    if integration_id not in INTEGRATION_SPECS and is_custom_api_reference(integration_id):
        record = await _custom_api_record(integration_id, tenant_id)
        configured = bool(record and record.is_active and record.configured)
        return IntegrationAvailability(
            integration_id=integration_id,
            configured=configured,
            source="tenant" if configured else "none",
            status="configured" if configured else "unconfigured",
            reason=None if configured else "Custom API integration is not configured in this tenant.",
        )
    custom_resolver = _CUSTOM_AVAILABILITY_RESOLVERS.get(integration_id)
    if custom_resolver is not None:
        availability = await custom_resolver(tenant_id)
        if availability.integration_id != integration_id:
            raise ValueError(
                f"Integration availability resolver for {integration_id!r} returned {availability.integration_id!r}."
            )
        return availability

    spec = INTEGRATION_SPECS[integration_id]
    if spec.credential_mode == "managed_oauth_installation":
        return await _get_managed_oauth_integration_availability(integration_id, tenant_id)

    if not spec.uses_external_api_keys:
        # Native/provider-specific integrations are provisioned through their
        # own rails unless they register a resolver above. Do not hide declared
        # tools merely because they do not have tenant_external_api_key fields.
        return IntegrationAvailability(
            integration_id=integration_id,
            configured=True,
            source="default",
            status="configured",
        )

    statuses = await _get_external_integration_statuses(tenant_id)
    return _integration_availability_from_statuses(integration_id, statuses)


async def _custom_api_record(integration_id: str, tenant_id: str | None) -> CustomApiIntegrationRecord | None:
    """The tenant's custom API definition for ``integration_id`` (id or slug), read once per request."""
    if not tenant_id:
        return None
    from framework.integrations.custom_api_service import get_custom_api_integration_service

    return await resolve_request_cached_integration_availability(
        ("custom_api_record", tenant_id, integration_id),
        lambda: get_custom_api_integration_service().get_integration(tenant_id, integration_id),
    )


async def _integration_display_name(integration_id: str, tenant_id: str | None) -> str | None:
    """The manifest display name, or a custom API's own name; null for a custom API the tenant does not define."""
    if integration_id in INTEGRATION_SPECS:
        return INTEGRATION_SPECS[integration_id].display_name
    record = await _custom_api_record(integration_id, tenant_id)
    return record.display_name if record is not None else None


async def _get_external_integration_statuses(tenant_id: str | None) -> list[IntegrationStatus]:
    return await resolve_request_cached_integration_availability(
        ("external_statuses", tenant_id or ""),
        lambda: get_tenant_external_api_key_service().list_integration_status(tenant_id),
    )


def _integration_availability_from_statuses(
    integration_id: str,
    statuses: Iterable[IntegrationStatus],
) -> IntegrationAvailability:
    for status in statuses:
        if status.integration_id != integration_id:
            continue
        configured = _status_configured(status)
        source = _status_source(status)
        return IntegrationAvailability(
            integration_id=integration_id,
            configured=configured,
            source=source,
            status=status.status,
            reason=None if configured else f"{status.display_name} integration is not configured.",
        )
    raise ValueError(f"Integration {integration_id!r} status could not be resolved.")


async def _get_managed_oauth_integration_availability(
    integration_id: str,
    tenant_id: str | None,
) -> IntegrationAvailability:
    if integration_id == "slack_agent":
        snapshot = await _get_slack_availability_snapshot(tenant_id)
        return snapshot.for_integration()
    raise ValueError(f"Managed OAuth integration {integration_id!r} does not have an availability resolver.")


async def _get_slack_availability_snapshot(
    tenant_id: str | None,
) -> SlackIntegrationAvailabilitySnapshot:
    from framework.services.slack_integration_service import resolve_slack_availability_snapshot

    user_subject = get_effective_user_subject()
    return await resolve_request_cached_integration_availability(
        ("slack_snapshot", tenant_id or "", user_subject or ""),
        lambda: resolve_slack_availability_snapshot(
            tenant_id,
            INTEGRATION_SPECS["slack_agent"].capabilities,
        ),
    )


async def filter_required_integration_tools(
    tools: list[_NamedToolT],
    *,
    tenant_id: str | None = None,
) -> list[_NamedToolT]:
    """Drop tools whose required integration credentials do not resolve."""
    eval_environment = active_eval_tool_catalog()
    if eval_environment is not None:
        from framework.evals.dispatcher import eval_environment_includes_tool

    mocked_tool_ids: set[int] = set()
    required_by_tool: dict[int, tuple[ToolIntegrationDependency, ...]] = {}
    for tool in tools:
        if eval_environment is not None and eval_environment_includes_tool(eval_environment, tool.name):
            mocked_tool_ids.add(id(tool))
            continue
        required_by_tool[id(tool)] = _required_integration_dependencies_for_tool(tool)
    required_dependencies = tuple(
        dict.fromkeys(dependency for dependencies in required_by_tool.values() for dependency in dependencies)
    )
    availability_by_dependency = {}
    blocked_dependencies = set()
    for dependency in required_dependencies:
        try:
            availability_by_dependency[dependency] = await get_integration_dependency_availability(
                dependency, tenant_id=tenant_id
            )
        except ToolError as exc:
            if eval_environment is None or exc.error_type != "EVAL_ENVIRONMENT_EGRESS_BLOCKED":
                raise
            # An unmocked integration cannot be admitted through a lookup forbidden by fixture isolation.
            blocked_dependencies.add(dependency)
    return [
        tool
        for tool in tools
        if id(tool) in mocked_tool_ids
        or all(
            dependency not in blocked_dependencies and availability_by_dependency[dependency].available
            for dependency in required_by_tool[id(tool)]
        )
    ]


async def build_tool_integration_availability_snapshot(
    tools: Iterable[_NamedTool],
    *,
    tenant_id: str | None = None,
    include_runtime_only: bool = True,
) -> ToolIntegrationAvailabilitySnapshot:
    """Resolve tool integration state once per concrete provider/capability dependency."""
    dependencies_by_tool_name: dict[str, tuple[ToolIntegrationDependency, ...]] = {}
    errors_by_tool_name: dict[str, Exception] = {}
    unique_dependencies: dict[IntegrationDependencyKey, ToolIntegrationDependency] = {}
    for tool in tools:
        try:
            dependencies = _integration_dependencies_for_tool(
                tool,
                include_runtime_only=include_runtime_only,
                include_declared_dependencies=True,
            )
        except Exception as exc:  # noqa: BLE001 - preserve per-tool lookup failure isolation in catalog callers.
            errors_by_tool_name[tool.name] = exc
            continue
        dependencies_by_tool_name[tool.name] = dependencies
        for dependency in dependencies:
            unique_dependencies.setdefault(_integration_dependency_key(dependency), dependency)

    effective_tenant_id = tenant_id if tenant_id is not None else get_current_tenant()
    ensure_request_cache()

    async def resolve_dependency(
        dependency: ToolIntegrationDependency,
    ) -> ToolIntegrationDependencyAvailability:
        provider_id = dependency.provider_id
        spec = INTEGRATION_SPECS.get(provider_id) if provider_id is not None else None
        if spec and spec.uses_external_api_keys and provider_id not in _CUSTOM_AVAILABILITY_RESOLVERS:
            statuses = await _get_external_integration_statuses(effective_tenant_id)
            integration_availability = _integration_availability_from_statuses(spec.provider_id, statuses)
            return _dependency_availability_from_integration(
                dependency, integration_availability, display_name=spec.display_name
            )
        return await get_integration_dependency_availability(dependency, tenant_id=effective_tenant_id)

    dependency_keys = tuple(unique_dependencies)
    resolved_dependencies = await asyncio.gather(
        *(resolve_dependency(unique_dependencies[key]) for key in dependency_keys),
        return_exceptions=True,
    )
    availability_by_dependency: dict[IntegrationDependencyKey, ToolIntegrationDependencyAvailability] = {}
    errors_by_dependency: dict[IntegrationDependencyKey, Exception] = {}
    for dependency_key, result in zip(dependency_keys, resolved_dependencies, strict=True):
        if isinstance(result, asyncio.CancelledError):
            raise result
        if isinstance(result, Exception):
            errors_by_dependency[dependency_key] = result
        elif isinstance(result, BaseException):
            raise result
        else:
            availability_by_dependency[dependency_key] = result

    return ToolIntegrationAvailabilitySnapshot(
        dependencies_by_tool_name=dependencies_by_tool_name,
        availability_by_dependency=availability_by_dependency,
        errors_by_dependency=errors_by_dependency,
        errors_by_tool_name=errors_by_tool_name,
    )


async def get_integration_dependency_availability(
    dependency: ToolIntegrationDependency,
    *,
    tenant_id: str | None = None,
) -> ToolIntegrationDependencyAvailability:
    """Return non-secret availability for one tool dependency."""
    effective_tenant_id = tenant_id if tenant_id is not None else get_current_tenant()
    if dependency.provider_id is None:
        return await _capability_dependency_availability(dependency, tenant_id=effective_tenant_id)
    if dependency.provider_id not in INTEGRATION_SPECS and not is_custom_api_reference(dependency.provider_id):
        raise ValueError(f"Unknown integration id {dependency.provider_id!r}.")

    custom_resolver = _CUSTOM_DEPENDENCY_AVAILABILITY_RESOLVERS.get(dependency.provider_id)
    if custom_resolver is not None:
        result = await custom_resolver(effective_tenant_id, dependency, get_auth_principal())
        if (
            result.provider_id != dependency.provider_id
            or result.display_name != INTEGRATION_SPECS[dependency.provider_id].display_name
            or result.capability != dependency.capability
            or result.required != dependency.required
            or result.visibility != dependency.visibility
        ):
            raise ValueError("Integration dependency resolver returned a different dependency contract.")
        return result
    spec = INTEGRATION_SPECS.get(dependency.provider_id)
    if spec and spec.credential_mode == "managed_oauth_installation" and dependency.provider_id == "slack_agent":
        snapshot = await _get_slack_availability_snapshot(effective_tenant_id)
        return snapshot.for_dependency(dependency)

    availability = await get_integration_availability(dependency.provider_id, tenant_id=effective_tenant_id)
    return _dependency_availability_from_integration(
        dependency,
        availability,
        display_name=await _integration_display_name(dependency.provider_id, effective_tenant_id),
    )


async def _capability_dependency_availability(
    dependency: ToolIntegrationDependency,
    *,
    tenant_id: str | None,
) -> ToolIntegrationDependencyAvailability:
    """Any one configured integration that declares the dependency's capability satisfies it."""
    capability = cast(str, dependency.capability)
    configured_sources = {
        availability.source
        for availability in [
            await get_integration_availability(provider_id, tenant_id=tenant_id)
            for provider_id in integration_providers_for_capability(capability)
        ]
        if availability.configured
    }
    configured = bool(configured_sources)
    if not configured:
        source = "none"
    elif len(configured_sources) == 1:
        source = next(iter(configured_sources))
    else:
        source = "mixed"
    return ToolIntegrationDependencyAvailability(
        provider_id=None,
        display_name=None,
        required=dependency.required,
        capability=capability,
        visibility=dependency.visibility,
        configured=configured,
        available=configured or not dependency.required,
        source=cast(IntegrationDependencySource, source),
        missing_fields=(),
        fields=(),
        missing_capabilities=(capability,) if dependency.required and not configured else (),
        reason=None if configured else f"No {capability} integration is configured.",
    )


def _dependency_availability_from_integration(
    dependency: ToolIntegrationDependency,
    availability: IntegrationAvailability,
    *,
    display_name: str | None,
) -> ToolIntegrationDependencyAvailability:
    configured = availability.configured
    source = cast(
        IntegrationDependencySource,
        availability.source if availability.source in {"tenant", "platform", "default", "shared", "mixed"} else "none",
    )
    missing_capabilities = (
        (dependency.capability,) if dependency.required and dependency.capability and not configured else ()
    )
    return ToolIntegrationDependencyAvailability(
        provider_id=dependency.provider_id,
        display_name=display_name,
        required=dependency.required,
        capability=dependency.capability,
        visibility=dependency.visibility,
        configured=configured,
        available=configured or not dependency.required,
        source=source,
        missing_fields=(),
        fields=(),
        missing_capabilities=missing_capabilities,
        reason=availability.reason,
    )


def _integration_dependency_key(dependency: ToolIntegrationDependency) -> IntegrationDependencyKey:
    return dependency.provider_id, dependency.capability


def _project_dependency_availability(
    availability: ToolIntegrationDependencyAvailability,
    dependency: ToolIntegrationDependency,
) -> ToolIntegrationDependencyAvailability:
    return replace(
        availability,
        required=dependency.required,
        visibility=dependency.visibility,
        available=availability.configured or not dependency.required,
        missing_capabilities=(
            (dependency.capability,)
            if dependency.required and dependency.capability is not None and not availability.configured
            else ()
        ),
    )


def _integration_dependencies_for_tool(
    tool: _NamedTool,
    *,
    include_runtime_only: bool,
    include_declared_dependencies: bool,
) -> tuple[ToolIntegrationDependency, ...]:
    if include_declared_dependencies:
        declared_dependencies = normalize_tool_integration_dependencies(
            getattr(tool, "integration_dependencies", ()),
            owner_label=f"Tool {tool.name!r}",
        )
        if declared_dependencies:
            if include_runtime_only:
                return declared_dependencies
            return catalog_visible_integration_dependencies(declared_dependencies)

    return toolkit_integration_dependencies(
        get_tool_integration_dependencies(tool.name), include_runtime_only=include_runtime_only
    )


def toolkit_integration_dependencies(
    entries: Iterable[IntegrationToolDependency],
    *,
    include_runtime_only: bool,
) -> tuple[ToolIntegrationDependency, ...]:
    """Express toolkit ``integration_id``/``mode`` entries as tool dependencies; the first entry per id wins."""
    dependencies: list[ToolIntegrationDependency] = []
    seen_provider_ids: set[str] = set()
    for dependency in entries:
        if dependency.integration_id in seen_provider_ids:
            continue
        if dependency.mode == IntegrationDependencyMode.RUNTIME_ONLY and not include_runtime_only:
            continue
        seen_provider_ids.add(dependency.integration_id)
        dependencies.append(
            ToolIntegrationDependency(
                provider_id=dependency.integration_id,
                required=dependency.mode == IntegrationDependencyMode.REQUIRED,
                visibility=(
                    TOOL_INTEGRATION_DEPENDENCY_VISIBILITY_RUNTIME
                    if dependency.mode == IntegrationDependencyMode.RUNTIME_ONLY
                    else "catalog"
                ),
            )
        )
    return tuple(dependencies)


def _required_integration_dependencies_for_tool(tool: _NamedTool) -> tuple[ToolIntegrationDependency, ...]:
    seen: set[str] = set()
    required_dependencies: list[ToolIntegrationDependency] = []
    for dependency in _integration_dependencies_for_tool(
        tool,
        include_runtime_only=False,
        include_declared_dependencies=AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED,
    ):
        dependency_key = f"{dependency.provider_id}:{dependency.capability or '*'}"
        if not dependency.required or dependency_key in seen:
            continue
        seen.add(dependency_key)
        required_dependencies.append(dependency)
    return tuple(required_dependencies)


def get_required_integration_ids_for_agent(
    agent_name: str,
    *,
    parent_agent_name: str | None = None,
) -> tuple[str, ...]:
    """Return manifest-declared required integrations for an agent surface."""
    seen: set[str] = set()
    required_ids: list[str] = []
    for spec in INTEGRATION_SPECS.values():
        for binding in spec.agent_bindings:
            if binding.agent_name != agent_name:
                continue
            if parent_agent_name is not None and binding.parent_agent_name not in (None, parent_agent_name):
                continue
            if spec.provider_id in seen:
                continue
            seen.add(spec.provider_id)
            required_ids.append(spec.provider_id)
    return tuple(required_ids)


async def agent_available_for_integrations(
    agent_name: str,
    *,
    parent_agent_name: str | None = None,
    tenant_id: str | None = None,
) -> bool:
    """Return whether an agent's manifest-declared integrations are available."""
    required_ids = get_required_integration_ids_for_agent(agent_name, parent_agent_name=parent_agent_name)
    if not required_ids:
        return True
    try:
        availability_by_id = {
            integration_id: await get_integration_availability(integration_id, tenant_id=tenant_id)
            for integration_id in required_ids
        }
    except ToolError as exc:
        if active_eval_tool_catalog() is not None and exc.error_type == "EVAL_ENVIRONMENT_EGRESS_BLOCKED":
            return False
        raise
    return all(availability.configured for availability in availability_by_id.values())


async def resolve_required_integration_api_key(
    provider: str,
    *,
    integration_id: str,
    tool_name: str,
    tenant_id: str | None = None,
) -> str:
    """Resolve a provider key or raise INTEGRATION_NOT_CONFIGURED whose details name the integration."""
    details = integration_error_details(integration_id)
    availability = await get_integration_availability(integration_id, tenant_id=tenant_id)
    if not availability.configured:
        raise ToolError(
            availability.reason or f"{details['integration_display_name']} integration is not configured.",
            tool_name=tool_name,
            is_retryable=False,
            error_type="INTEGRATION_NOT_CONFIGURED",
            details=details,
        )

    api_key = await resolve_external_api_key(provider, tenant_id=tenant_id)
    if api_key:
        return api_key
    raise ToolError(
        f"{details['integration_display_name']} integration is not configured.",
        tool_name=tool_name,
        is_retryable=False,
        error_type="INTEGRATION_NOT_CONFIGURED",
        details=details,
    )


__all__ = [
    "agent_available_for_integrations",
    "build_tool_integration_availability_snapshot",
    "clear_integration_availability_resolvers",
    "get_required_integration_ids_for_agent",
    "IntegrationAvailability",
    "IntegrationAvailabilityResolver",
    "IntegrationDependencyAvailabilityResolver",
    "filter_required_integration_tools",
    "get_integration_availability",
    "get_integration_dependency_availability",
    "toolkit_integration_dependencies",
    "register_integration_availability_resolver",
    "resolve_required_integration_api_key",
    "resolve_request_cached_integration_availability",
    "ToolIntegrationAvailabilitySnapshot",
]
