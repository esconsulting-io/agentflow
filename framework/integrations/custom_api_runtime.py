"""Runtime tool facade for reviewed tenant-defined HTTP operations."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from urllib.parse import quote, urljoin

import aiohttp

from framework.cancellation import await_with_cancellation
from framework.evals.context import guard_business_egress
from framework.exceptions import ToolExecutionError, ToolValidationError
from framework.integrations.custom_api_models import (
    CustomApiToolConfiguration,
    custom_api_storage_integration_id,
)
from framework.knowledge.sources.url_safety import PublicNetworkResolver, UnsafeUrlError, assert_url_fetch_allowed
from framework.models.approval_models import ApprovalConfig
from framework.models.executable import ExecutionContext
from framework.security.redaction import redact_text, redact_value
from framework.services.tenant_external_api_key_service import get_tenant_external_api_key_service
from framework.tools.runtime_context import ToolRuntimeContext
from framework.tools.tool import _UNSET, Tool, _Sentinel

_MAX_RESPONSE_BYTES = 1024 * 1024


async def _custom_api_runtime_placeholder() -> None:
    raise RuntimeError("CustomApiTool executes through _execute_live_with_retry")


async def _bounded_body(response: aiohttp.ClientResponse) -> bytes:
    declared = response.headers.get("Content-Length")
    if declared is not None:
        try:
            if int(declared) > _MAX_RESPONSE_BYTES:
                raise ValueError("API response exceeds the 1 MiB limit")
        except ValueError as exc:
            if str(exc).startswith("API response"):
                raise
    body = bytearray()
    async for chunk in response.content.iter_chunked(64 * 1024):
        body.extend(chunk)
        if len(body) > _MAX_RESPONSE_BYTES:
            raise ValueError("API response exceeds the 1 MiB limit")
    return bytes(body)


class CustomApiTool(Tool):
    """A fixed-method, fixed-path operation projected into the tool catalog."""

    def __init__(
        self,
        *,
        name: str,
        description: str | None,
        api_config: CustomApiToolConfiguration,
        require_approval: bool = True,
        approval_timeout: int | None = None,
        execution_timeout: float = 30.0,
    ) -> None:
        self.api_config = api_config
        approval = ApprovalConfig(enabled=True, timeout_seconds=approval_timeout) if require_approval else None
        super().__init__(
            name=name,
            description=description or "",
            func=_custom_api_runtime_placeholder,
            function_code=None,
            source="custom",
            group="API Integrations",
            icon="plug-2",
            secure_execution=False,
            execution_timeout=execution_timeout,
            timeout=execution_timeout,
            approval_config=approval,
            auth="service",
            supports_async=False,
            args_schema=api_config.input_schema,
        )

    async def _execute_live_with_retry(
        self,
        validated_args: dict[str, Any],
        context: ExecutionContext,
        runtime: ToolRuntimeContext,
        execution_timeout_override: float | None | _Sentinel = _UNSET,
    ) -> Any:
        tenant_id = runtime.identity.tenant_id
        if not tenant_id:
            raise ToolExecutionError(
                message="Custom API tools require a tenant execution context",
                tool_name=self.name,
                inputs={},
                execution_id=context.call_id,
                is_retryable=False,
                error_type="CUSTOM_API_TENANT_REQUIRED",
            )
        timeout = self._effective_execution_timeout(execution_timeout_override)
        try:
            return await await_with_cancellation(
                self._call_api(validated_args, tenant_id=tenant_id, timeout=timeout),
                cancellation_token=context.cancellation_token,
                call_id=context.call_id,
                timeout=timeout,
            )
        except (ToolExecutionError, ToolValidationError):
            raise
        except asyncio.TimeoutError as exc:
            error = self._execution_error("Custom API request timed out", validated_args, context, "CUSTOM_API_TIMEOUT")
            raise error from exc
        except (aiohttp.ClientError, UnsafeUrlError, ValueError, RuntimeError) as exc:
            message = redact_text(str(exc), max_chars=500) or "Custom API request failed"
            raise self._execution_error(message, validated_args, context, "CUSTOM_API_REQUEST_FAILED") from exc

    def _execution_error(
        self,
        message: str,
        inputs: dict[str, Any],
        context: ExecutionContext,
        error_type: str,
    ) -> ToolExecutionError:
        return ToolExecutionError(
            message=message,
            tool_name=self.name,
            inputs=redact_value(inputs),
            execution_id=context.call_id,
            is_retryable=False,
            error_type=error_type,
        )

    async def _call_api(self, arguments: dict[str, Any], *, tenant_id: str, timeout: float) -> dict[str, Any]:
        from framework.integrations.custom_api_service import get_custom_api_integration_service

        integration = await get_custom_api_integration_service().get_runtime_definition(
            tenant_id, self.api_config.integration_id
        )
        if integration is None or not integration.is_active:
            raise RuntimeError("Custom API integration is not active")

        path = self.api_config.path
        query: dict[str, Any] = {}
        for parameter in self.api_config.parameters:
            value = arguments.get(parameter.name)
            if parameter.location == "path":
                path = path.replace("{" + parameter.name + "}", quote(str(value), safe=""))
            elif value is not None:
                query[parameter.name] = value
        url = urljoin(integration.base_url.rstrip("/") + "/", path.lstrip("/"))
        await assert_url_fetch_allowed(url)
        guard_business_egress(boundary="custom_api", operation=self.api_config.operation_key)

        headers = {"Accept": "application/json"}
        if integration.auth_type == "api_key":
            api_key = await get_tenant_external_api_key_service().resolve_stored_credential(
                tenant_id=tenant_id,
                integration_id=custom_api_storage_integration_id(self.api_config.integration_id),
                field_id="api_key",
            )
            if not api_key:
                raise RuntimeError("Custom API credential is not configured")
            headers[integration.auth_header_name or "Authorization"] = api_key

        connector = aiohttp.TCPConnector(resolver=PublicNetworkResolver())
        request_timeout = aiohttp.ClientTimeout(total=float(timeout))
        async with (
            aiohttp.ClientSession(connector=connector, timeout=request_timeout) as session,
            session.request(
                self.api_config.method,
                url,
                params=query or None,
                json=arguments.get("body") if self.api_config.has_request_body else None,
                headers=headers,
                allow_redirects=False,
            ) as response,
        ):
            body = await _bounded_body(response)
            if response.status >= 400:
                raise RuntimeError(f"Custom API returned HTTP {response.status}")
            if not body:
                return {"status_code": response.status, "data": None}
            content_type = response.headers.get("Content-Type", "").lower()
            if "json" in content_type:
                try:
                    data = json.loads(body)
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ValueError("Custom API returned malformed JSON") from exc
                return {"status_code": response.status, "data": data}
            return {
                "status_code": response.status,
                "text": body.decode(response.charset or "utf-8", errors="replace"),
            }


__all__ = ["CustomApiTool"]
