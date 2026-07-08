"""Tenant-scoped integration availability helpers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol, TypeVar

from config.settings import AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED
from framework.database.connection import get_current_tenant
from framework.exceptions import ToolError
from framework.integrations.tool_dependencies import get_required_integration_ids_for_tool
from framework.services.tenant_external_api_key_service import (
    INTEGRATION_SPECS,
    IntegrationStatus,
    get_tenant_external_api_key_service,
    resolve_external_api_key,
)
from framework.tools.integration_dependencies import normalize_tool_integration_dependencies


class _NamedTool(Protocol):
    name: str


_NamedToolT = TypeVar("_NamedToolT", bound=_NamedTool)


@dataclass(frozen=True)
class IntegrationAvailability:
    integration_id: str
    configured: bool
    source: str
    status: str
    reason: str | None = None


IntegrationAvailabilityResolver = Callable[[str | None], Awaitable[IntegrationAvailability]]
_CUSTOM_AVAILABILITY_RESOLVERS: dict[str, IntegrationAvailabilityResolver] = {}


def register_integration_availability_resolver(
    integration_id: str,
    resolver: IntegrationAvailabilityResolver,
) -> None:
    """Register provider-specific availability for non-API-key integrations."""
    if integration_id not in INTEGRATION_SPECS:
        raise ValueError(f"Unknown integration id {integration_id!r}.")
    if not callable(resolver):
        raise TypeError("integration availability resolver must be callable")
    _CUSTOM_AVAILABILITY_RESOLVERS[integration_id] = resolver


def clear_integration_availability_resolvers() -> None:
    """Clear custom availability resolvers. Intended for isolated unit tests."""
    _CUSTOM_AVAILABILITY_RESOLVERS.clear()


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
    if integration_id not in INTEGRATION_SPECS:
        raise ValueError(f"Unknown integration id {integration_id!r}.")
    effective_tenant_id = tenant_id if tenant_id is not None else get_current_tenant()
    custom_resolver = _CUSTOM_AVAILABILITY_RESOLVERS.get(integration_id)
    if custom_resolver is not None:
        availability = await custom_resolver(effective_tenant_id)
        if availability.integration_id != integration_id:
            raise ValueError(
                f"Integration availability resolver for {integration_id!r} returned {availability.integration_id!r}."
            )
        return availability

    spec = INTEGRATION_SPECS[integration_id]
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

    statuses = await get_tenant_external_api_key_service().list_integration_status(effective_tenant_id)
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


async def filter_required_integration_tools(
    tools: list[_NamedToolT],
    *,
    tenant_id: str | None = None,
) -> list[_NamedToolT]:
    """Drop tools whose required integration credentials do not resolve."""
    required_by_tool = {id(tool): _required_integration_ids_for_tool(tool) for tool in tools}
    required_ids = sorted(
        {integration_id for required_ids in required_by_tool.values() for integration_id in required_ids}
    )
    if not required_ids:
        return tools

    availability_by_id = {
        integration_id: await get_integration_availability(integration_id, tenant_id=tenant_id)
        for integration_id in required_ids
    }
    return [
        tool
        for tool in tools
        if all(availability_by_id[integration_id].configured for integration_id in required_by_tool[id(tool)])
    ]


def _required_integration_ids_for_tool(tool: _NamedTool) -> tuple[str, ...]:
    if not AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED:
        return get_required_integration_ids_for_tool(tool.name)

    declared_dependencies = normalize_tool_integration_dependencies(
        getattr(tool, "integration_dependencies", ()),
        owner_label=f"Tool {tool.name!r}",
    )
    if declared_dependencies:
        seen: set[str] = set()
        required_ids: list[str] = []
        for dependency in declared_dependencies:
            if not dependency.required or dependency.provider_id in seen:
                continue
            seen.add(dependency.provider_id)
            required_ids.append(dependency.provider_id)
        return tuple(required_ids)
    return get_required_integration_ids_for_tool(tool.name)


async def resolve_required_integration_api_key(
    provider: str,
    *,
    integration_id: str,
    tool_name: str,
    display_name: str,
    tenant_id: str | None = None,
) -> str:
    """Resolve a provider key or raise a tool-shaped integration error."""
    availability = await get_integration_availability(integration_id, tenant_id=tenant_id)
    if not availability.configured:
        raise ToolError(
            availability.reason or f"{display_name} integration is not configured.",
            tool_name=tool_name,
            is_retryable=False,
            error_type="INTEGRATION_NOT_CONFIGURED",
        )

    api_key = await resolve_external_api_key(provider, tenant_id=tenant_id)
    if api_key:
        return api_key
    raise ToolError(
        f"{display_name} integration is not configured.",
        tool_name=tool_name,
        is_retryable=False,
        error_type="INTEGRATION_NOT_CONFIGURED",
    )


__all__ = [
    "clear_integration_availability_resolvers",
    "IntegrationAvailability",
    "IntegrationAvailabilityResolver",
    "filter_required_integration_tools",
    "get_integration_availability",
    "register_integration_availability_resolver",
    "resolve_required_integration_api_key",
]
