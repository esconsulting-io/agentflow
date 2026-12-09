"""Python host bridge handlers for Deno sandbox tools."""

from __future__ import annotations

import asyncio
import base64
from concurrent import futures
from dataclasses import dataclass
import json
from typing import Any, Literal
from urllib.parse import urljoin, urlsplit

from config.settings import settings
from framework.connections.workspace_keys import WorkspaceApiKeyUnavailable, resolve_tenant_workspace_api_key
from framework.exceptions import ToolError
from framework.integrations.availability import get_integration_availability
from framework.integrations.custom_api_identity import is_custom_api_reference
from framework.integrations.manifests import INTEGRATION_SPECS, integration_error_details
from framework.integrations.tool_dependencies import IntegrationToolDependency, parse_tool_integration_dependencies
from framework.logging.enhanced_logger import get_logger
from framework.tools.sandbox.credential_policy import SandboxSourceIdentity, raw_credential_admission
from framework.utils.validation import trimmed_str_or_none


@dataclass(frozen=True)
class SandboxHostContext:
    tool_name: str
    tenant_id: str
    source_identity: SandboxSourceIdentity | None = None
    runtime: Literal["deno", "sugarbun"] = "deno"


logger = get_logger()

_HOST_RPC_TIMEOUT_SECONDS = 30.0


class SandboxHostBridge:
    """Resolve host RPC requests from a running Deno sandbox worker."""

    def __init__(
        self,
        context: SandboxHostContext,
        *,
        integration_dependencies: tuple[IntegrationToolDependency, ...] = (),
        event_loop: asyncio.AbstractEventLoop | None = None,
        network_allowlist: tuple[str, ...] = (),
    ) -> None:
        self._context = context
        self._dependencies = integration_dependencies
        self._event_loop = event_loop
        self._network_allowlist = network_allowlist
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
        source_identity: SandboxSourceIdentity | None = None,
    ) -> SandboxHostBridge:
        """Build a bridge scoped to one tool's persisted sandbox configuration."""
        return cls(
            SandboxHostContext(
                tool_name=tool_name,
                tenant_id=_require_tenant_id(tenant_id, tool_name=tool_name),
                source_identity=source_identity,
            ),
            integration_dependencies=integration_dependencies_from_configuration(tool_name, configuration),
            event_loop=event_loop,
            network_allowlist=tuple(configuration.get("network_allowlist", ())),
        )

    def handle(self, method: str, params: dict[str, Any] | None) -> Any:
        """Run a host RPC from a sandbox worker thread.

        Sandbox tools execute on a dedicated thread pool, but integration
        credential resolution uses the tenant asyncpg pool bound to the
        application's event loop, so ``handle_async`` is scheduled back onto
        ``event_loop``. A bridge without a running application loop is a
        wiring error: a fresh loop would use pool connections bound to
        another loop.
        """
        loop = self._event_loop
        if loop is None or not loop.is_running():
            raise ToolError(
                "Sandbox host RPC needs the application event loop",
                tool_name=self._context.tool_name,
                is_retryable=False,
                error_type="SANDBOX_HOST_ERROR",
            )
        future = asyncio.run_coroutine_threadsafe(self.handle_async(method, params or {}), loop)
        try:
            return future.result(timeout=_HOST_RPC_TIMEOUT_SECONDS)
        except futures.TimeoutError as exc:
            future.cancel()
            raise TimeoutError(f"Sandbox host RPC {method!r} timed out after {_HOST_RPC_TIMEOUT_SECONDS}s") from exc

    async def handle_async(self, method: str, params: dict[str, Any]) -> Any:
        if method == "http.request":
            return await self._http_request(params)
        if method == "integration.request":
            return await self._integration_request(params)
        if method == "integration.credential":
            if not settings.SANDBOX_RAW_INTEGRATION_CREDENTIALS_ENABLED:
                raise ToolError(
                    "Raw integration credentials are retired; use integration.client instead",
                    tool_name=self._context.tool_name,
                    is_retryable=False,
                    error_type="INTEGRATION_RAW_CREDENTIALS_RETIRED",
                )
            async with raw_credential_admission(
                self._context.source_identity,
                tenant_id=self._context.tenant_id,
                tool_name=self._context.tool_name,
                runtime=self._context.runtime,
            ):
                logger.warning(
                    "Deprecated sandbox raw credential access used; migrate the saved tool to integration.client",
                    event="sandbox.raw_integration_credentials_used",
                    data={"tenant": self._context.tenant_id, "tool_name": self._context.tool_name},
                )
                return await self._integration_credential(params)
        raise ToolError(
            f"Unsupported sandbox host method {method!r}",
            tool_name=self._context.tool_name,
            is_retryable=False,
            error_type="SANDBOX_HOST_ERROR",
        )

    async def _http_request(self, params: dict[str, Any]) -> dict[str, Any]:
        from framework.tools.sandbox.http_requests import MAX_SANDBOX_HTTP_BYTES, sandbox_http_request

        url = params.get("url")
        method = params.get("method", "GET")
        headers = params.get("headers", {})
        body = params.get("body_base64")
        if not isinstance(url, str) or not isinstance(method, str):
            raise ValueError("Sandbox HTTP requires a URL and method")
        if not isinstance(headers, dict) or any(
            not isinstance(k, str) or not isinstance(v, str) for k, v in headers.items()
        ):
            raise ValueError("Sandbox HTTP headers must be string pairs")
        if any(key.lower() in {"host", "content-length", "transfer-encoding", "connection"} for key in headers):
            raise ValueError("Sandbox HTTP cannot override transport-owned headers")
        if body is not None and not isinstance(body, str):
            raise ValueError("Sandbox HTTP body must be base64 text")
        if body is not None and len(body) > 4 * ((MAX_SANDBOX_HTTP_BYTES + 2) // 3):
            raise ValueError("Sandbox HTTP request exceeds the 1 MiB limit")
        return await sandbox_http_request(
            url,
            method=method,
            headers=headers,
            body=base64.b64decode(body, validate=True) if body is not None else None,
            allowed_hosts=self._network_allowlist,
        )

    async def _integration_request(self, params: dict[str, Any]) -> Any:
        from framework.security.redaction import redact_known_secrets

        integration_id = params.get("integration_id")
        path = params.get("path")
        if not isinstance(integration_id, str) or not isinstance(path, str):
            raise ValueError("Integration requests require integration_id and a relative path")
        if path != path.strip() or urlsplit(path).scheme or path.startswith("//") or "\\" in path:
            raise ValueError("Integration requests require a relative API path")
        self._assert_declared_dependency(integration_id)
        if not is_custom_api_reference(integration_id):
            raise ValueError("integration.client requires a custom API integration")
        connection = await self._custom_api_credentials(integration_id, self._context.tenant_id)
        base = connection["base_url"]
        url = urljoin(base.rstrip("/") + "/", path.lstrip("/")) if path else base
        if urlsplit(url).netloc != urlsplit(base).netloc:
            raise ValueError("Integration requests must use the saved API origin")
        options = params.get("options", {})
        if not isinstance(options, dict) or options.keys() - {"method", "headers", "body"}:
            raise ValueError("Integration request options must contain only method, headers and body")
        supplied_headers = options.get("headers", {})
        if not isinstance(supplied_headers, dict) or any(
            not isinstance(k, str) or not isinstance(v, str) for k, v in supplied_headers.items()
        ):
            raise ValueError("Integration HTTP headers must be string pairs")
        # Saved authentication is injected last; callers cannot change credentials or destination authority.
        headers = {k: v for k, v in supplied_headers.items() if k.lower() not in {"host", "authorization"}}
        auth_type = connection["auth_type"]
        key = connection.get("api_key")
        if auth_type != "none" and not key:
            raise ValueError("Integration credentials are not configured")
        if auth_type == "bearer":
            headers["Authorization"] = f"Bearer {key}"
        elif auth_type == "api_key":
            name = connection["auth_header_name"]
            headers = {k: v for k, v in headers.items() if k.lower() != name.lower()}
            headers[name] = key
        elif auth_type == "api_key_query":
            from urllib.parse import parse_qsl, urlencode, urlunsplit

            parsed = urlsplit(url)
            name = connection["auth_query_param"]
            query = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != name]
            url = urlunsplit(parsed._replace(query=urlencode([*query, (name, key)])))
        elif auth_type != "none":
            raise ValueError("Unsupported integration authentication method")
        body = json.dumps(options["body"]).encode() if "body" in options else None
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            response = await self._http_request(
                {
                    "url": url,
                    "method": options.get("method", "GET"),
                    "headers": headers,
                    "body_base64": base64.b64encode(body).decode() if body is not None else None,
                }
            )
        except Exception:  # noqa: BLE001 - transport errors may include injected query credentials
            raise ValueError("Integration request failed") from None
        if not 200 <= response["status"] < 300:
            raise ValueError(f"Integration API returned HTTP {response['status']}")
        if response["status"] == 204:
            return {"status": 204, "data": None}
        try:
            text = base64.b64decode(response["body_base64"]).decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("Integration API returned invalid JSON") from None
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            raise ValueError("Integration API returned invalid JSON") from None
        return {
            "status": response["status"],
            "data": redact_known_secrets(data, self._resolved_secrets),
        }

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
        spec = INTEGRATION_SPECS[integration_id]
        if not spec.uses_external_api_keys:
            availability = await get_integration_availability(integration_id, tenant_id=tenant_id)
            if not availability.configured:
                raise ToolError(
                    availability.reason or f"{details['integration_display_name']} integration is not configured.",
                    tool_name=self._context.tool_name,
                    is_retryable=False,
                    error_type="INTEGRATION_NOT_CONFIGURED",
                    details=details,
                )
            return {}

        try:
            api_key = await resolve_tenant_workspace_api_key(tenant_id, provider_id=integration_id)
        except WorkspaceApiKeyUnavailable as exc:
            raise ToolError(
                str(exc),
                tool_name=self._context.tool_name,
                is_retryable=False,
                error_type="INTEGRATION_NOT_CONFIGURED",
                details=details,
            ) from None
        resolved = {
            field.field_id: api_key.fields[field.field_id] for field in spec.fields if field.field_id in api_key.fields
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
    trimmed = trimmed_str_or_none(tenant_id)
    if trimmed is None:
        raise ToolError(
            "Tenant context is required for sandbox integration credentials",
            tool_name=tool_name,
            is_retryable=False,
            error_type="MISSING_TENANT_CONTEXT",
        )
    return trimmed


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
