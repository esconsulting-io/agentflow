"""Tenant-scoped integration availability helpers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, TypeVar

from framework.database.connection import get_current_tenant
from framework.exceptions import ToolError
from framework.integrations.tool_dependencies import get_required_integration_ids_for_tool
from framework.services.tenant_external_api_key_service import (
    INTEGRATION_SPECS,
    IntegrationStatus,
    get_tenant_external_api_key_service,
    resolve_external_api_key,
)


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
    required_ids = sorted(
        {integration_id for tool in tools for integration_id in get_required_integration_ids_for_tool(tool.name)}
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
        if all(
            availability_by_id[integration_id].configured
            for integration_id in get_required_integration_ids_for_tool(tool.name)
        )
    ]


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
    "IntegrationAvailability",
    "filter_required_integration_tools",
    "get_integration_availability",
    "resolve_required_integration_api_key",
]
