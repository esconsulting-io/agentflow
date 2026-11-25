"""Python host bridge handlers for Deno sandbox tools."""

from __future__ import annotations

import asyncio
from concurrent import futures
from dataclasses import dataclass
from typing import Any

from framework.exceptions import ToolError
from framework.integrations.availability import get_integration_availability
from framework.integrations.custom_api_identity import is_custom_api_reference
from framework.integrations.manifests import integration_error_details
from framework.integrations.tool_dependencies import IntegrationToolDependency, parse_tool_integration_dependencies
from framework.services.tenant_external_api_key_service import (
    INTEGRATION_SPECS,
    resolve_integration_credentials,
)


@dataclass(frozen=True)
class SandboxHostContext:
    tool_name: str
    tenant_id: str


_HOST_RPC_TIMEOUT_SECONDS = 30.0


class SandboxHostBridge:
    """Resolve host RPC requests from a running Deno sandbox worker."""

    def __init__(
        self,
        context: SandboxHostContext,
        *,
        integration_dependencies: tuple[IntegrationToolDependency, ...] = (),
        event_loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        self._context = context
        self._dependencies = integration_dependencies
        self._event_loop = event_loop
        self._resolved_secrets: set[str] = set()

    @property
    def resolved_secrets(self) -> frozenset[str]:
        """Credentials whose echoes the owning worker must redact from its output."""
        return frozenset(self._resolved_secrets)

    @classmethod
    def from_tool_configuration(
        cls,
        tool_name: str,
        configuration: dict[str, Any],
        *,
        tenant_id: str,
        event_loop: asyncio.AbstractEventLoop | None = None,
    ) -> SandboxHostBridge:
        """Build a bridge scoped to one tool's persisted sandbox configuration."""
        return cls(
            SandboxHostContext(tool_name=tool_name, tenant_id=_require_tenant_id(tenant_id, tool_name=tool_name)),
            integration_dependencies=integration_dependencies_from_configuration(tool_name, configuration),
            event_loop=event_loop,
        )

    def handle(self, method: str, params: dict[str, Any] | None) -> Any:
        """Run a host RPC from a sandbox worker thread.

        Sandbox tools execute on a dedicated thread pool, but integration
        credential resolution uses the tenant asyncpg pool bound to the
        application's event loop. When ``event_loop`` is provided and
        running, schedule ``handle_async`` back onto that loop instead of
        spinning up a fresh loop with ``asyncio.run``.
        """
        coro = self.handle_async(method, params or {})
        loop = self._event_loop
        if loop is not None and loop.is_running():
            future = asyncio.run_coroutine_threadsafe(coro, loop)
            try:
                return future.result(timeout=_HOST_RPC_TIMEOUT_SECONDS)
            except futures.TimeoutError as exc:
                future.cancel()
                raise TimeoutError(f"Sandbox host RPC {method!r} timed out after {_HOST_RPC_TIMEOUT_SECONDS}s") from exc
        return asyncio.run(coro)

    async def handle_async(self, method: str, params: dict[str, Any]) -> Any:
        if method == "integration.credential":
            return await self._integration_credential(params)
        raise ToolError(
            f"Unsupported sandbox host method {method!r}",
            tool_name=self._context.tool_name,
            is_retryable=False,
            error_type="SANDBOX_HOST_ERROR",
        )

    async def _integration_credential(self, params: dict[str, Any]) -> dict[str, str]:
        tenant_id = _require_tenant_id(self._context.tenant_id, tool_name=self._context.tool_name)
        integration_id = params.get("integration_id")
        if not isinstance(integration_id, str) or not integration_id.strip():
            raise ToolError(
                "integration.credential requires integration_id",
                tool_name=self._context.tool_name,
                is_retryable=False,
                error_type="INVALID_ARGUMENT",
            )
        integration_id = integration_id.strip()
        self._assert_declared_dependency(integration_id)
        if integration_id not in INTEGRATION_SPECS and is_custom_api_reference(integration_id):
            return await self._custom_api_credentials(integration_id, tenant_id)
        if integration_id not in INTEGRATION_SPECS:
            raise ToolError(
                f"Unknown integration id {integration_id!r}",
                tool_name=self._context.tool_name,
                is_retryable=False,
                error_type="INVALID_ARGUMENT",
            )

        details = integration_error_details(integration_id)
        availability = await get_integration_availability(integration_id, tenant_id=tenant_id)
        if not availability.configured:
            raise ToolError(
                availability.reason or f"{details['integration_display_name']} integration is not configured.",
                tool_name=self._context.tool_name,
                is_retryable=False,
                error_type="INTEGRATION_NOT_CONFIGURED",
                details=details,
            )

        credentials = await resolve_integration_credentials(integration_id, tenant_id=tenant_id)
        spec = INTEGRATION_SPECS[integration_id]
        missing_required = [
            field.field_id for field in spec.fields if field.required and field.field_id not in credentials
        ]
        if missing_required:
            raise ToolError(
                f"{details['integration_display_name']} integration is not configured.",
                tool_name=self._context.tool_name,
                is_retryable=False,
                error_type="INTEGRATION_NOT_CONFIGURED",
                details=details,
            )
        resolved = {
            field.field_id: credentials[field.field_id] for field in spec.fields if field.field_id in credentials
        }
        self._resolved_secrets.update(
            resolved[field.field_id] for field in spec.fields if field.secret and field.field_id in resolved
        )
        return resolved

    async def _custom_api_credentials(self, integration_id: str, tenant_id: str) -> dict[str, str]:
        from framework.integrations.custom_api_connection import CustomApiScopeDeniedError, resolve_custom_api_key
        from framework.integrations.custom_api_service import get_custom_api_integration_service

        definition = await get_custom_api_integration_service().get_runtime_definition(tenant_id, integration_id)
        if definition is None or not definition.is_active:
            raise ToolError(
                "Custom API integration is not available in this tenant.",
                tool_name=self._context.tool_name,
                is_retryable=False,
                error_type="INTEGRATION_NOT_CONFIGURED",
                details={"integration_id": integration_id},
            )
        credentials = {"base_url": definition.base_url, "auth_type": definition.auth_type}
        try:
            key = await resolve_custom_api_key(definition, tenant_id)
        except CustomApiScopeDeniedError as exc:
            raise ToolError(
                str(exc),
                tool_name=self._context.tool_name,
                is_retryable=False,
                error_type="INTEGRATION_SCOPE_DISABLED",
            ) from None
        except ValueError:
            raise ToolError(
                f"{definition.display_name} credential is not configured.",
                tool_name=self._context.tool_name,
                is_retryable=False,
                error_type="INTEGRATION_NOT_CONFIGURED",
                details={"integration_id": integration_id, "integration_display_name": definition.display_name},
            ) from None
        if key:
            self._resolved_secrets.add(key)
            credentials["api_key"] = key
        if definition.auth_header_name:
            credentials["auth_header_name"] = definition.auth_header_name
        if definition.auth_query_param:
            credentials["auth_query_param"] = definition.auth_query_param
        return credentials

    def _assert_declared_dependency(self, integration_id: str) -> None:
        declared = {dependency.integration_id for dependency in self._dependencies}
        if integration_id not in declared:
            raise ToolError(
                f"Tool {self._context.tool_name!r} has not declared integration dependency {integration_id!r}",
                tool_name=self._context.tool_name,
                is_retryable=False,
                error_type="INTEGRATION_NOT_DECLARED",
            )


def _require_tenant_id(tenant_id: str | None, *, tool_name: str) -> str:
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise ToolError(
            "Tenant context is required for sandbox integration credentials",
            tool_name=tool_name,
            is_retryable=False,
            error_type="MISSING_TENANT_CONTEXT",
        )
    return tenant_id.strip()


def integration_dependencies_from_configuration(
    tool_name: str,
    configuration: dict[str, Any],
) -> tuple[IntegrationToolDependency, ...]:
    """Parse the persisted ``integration_dependencies`` of a sandbox tool; malformed entries raise ``ToolError``."""
    if "integration_dependencies" not in configuration:
        return ()
    try:
        return parse_tool_integration_dependencies(tool_name, configuration["integration_dependencies"])
    except ValueError as exc:
        raise ToolError(
            str(exc),
            tool_name=tool_name,
            is_retryable=False,
            error_type="CONFIGURATION_ERROR",
        ) from exc


__all__ = [
    "SandboxHostBridge",
    "SandboxHostContext",
    "integration_dependencies_from_configuration",
]
