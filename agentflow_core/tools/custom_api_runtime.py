"""Runtime tool facade for reviewed tenant-defined HTTP operations."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from urllib.parse import quote, urljoin

import aiohttp

from agentflow_core.approval_config import ApprovalConfig
from agentflow_core.cancellation import await_with_cancellation
from agentflow_core.evals.context import guard_business_egress
from agentflow_core.exceptions import ToolExecutionError, ToolValidationError
from agentflow_core.execution.runtime_context import ToolRuntimeContext
from agentflow_core.integrations import custom_api_catalog
from agentflow_core.integrations.custom_api_connection import custom_api_auth, resolve_custom_api_key
from agentflow_core.integrations.custom_api_models import (
    CustomApiToolConfiguration,
)
from agentflow_core.models.executable import ExecutionContext
from agentflow_core.security.redaction import redact_text, redact_value
from agentflow_core.security.url_safety import PublicNetworkResolver, UnsafeUrlError, assert_url_fetch_allowed
from agentflow_core.tools.tool import Tool
from agentflow_core.utils.http_client import create_http_session

_MAX_RESPONSE_BYTES = 1024 * 1024


async def _custom_api_runtime_placeholder() -> None:
    raise RuntimeError("CustomApiTool executes through _execute_live")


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

    CATALOG_GROUP = "API Integrations"
    CATALOG_ICON = "plug-2"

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
            group=self.CATALOG_GROUP,
            icon=self.CATALOG_ICON,
            secure_execution=False,
            execution_timeout=execution_timeout,
            timeout=execution_timeout,
            approval_config=approval,
            auth="service",
            supports_async=False,
            args_schema=api_config.input_schema,
        )

    async def _execute_live(
        self,
        validated_args: dict[str, Any],
        context: ExecutionContext,
        runtime: ToolRuntimeContext,
        *,
        call_timeout: float,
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
        try:
            return await await_with_cancellation(
                self._call_api(validated_args, tenant_id=tenant_id, timeout=call_timeout),
                cancellation_token=context.cancellation_token,
                call_id=context.call_id,
                timeout=call_timeout,
            )
        except (ToolExecutionError, ToolValidationError):
            raise
        except asyncio.TimeoutError as exc:
            error = self._execution_error("Custom API request timed out", validated_args, context, "CUSTOM_API_TIMEOUT")
            raise error from exc
        except (aiohttp.ClientError, UnsafeUrlError, ValueError, RuntimeError) as exc:
            message = (
                "Custom API request failed"
                if isinstance(exc, aiohttp.ClientError)
                else (redact_text(str(exc), max_chars=500) or "Custom API request failed")
            )
            raise self._execution_error(message, validated_args, context, "CUSTOM_API_REQUEST_FAILED") from None

    @property
    def returns_external_content(self) -> bool:
        """Every result is written by an external service, so it marks the conversation as untrusted content."""
        return True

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

    async def _call_api(self, arguments: dict[str, Any], *, tenant_id: str, timeout: float) -> dict[str, Any]:  # noqa: ASYNC109  # ASYNC-1[transport-timeout]: the function enforces this deadline itself

        integration = await custom_api_catalog.get_custom_api_catalog().get_runtime_definition(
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
        api_key = await resolve_custom_api_key(integration, tenant_id)
        auth_headers, auth_query = custom_api_auth(integration, api_key)
        headers.update(auth_headers)
        query.update(auth_query)

        connector = aiohttp.TCPConnector(resolver=PublicNetworkResolver())
        request_timeout = aiohttp.ClientTimeout(total=float(timeout))
        async with (
            create_http_session(connector=connector, timeout=request_timeout) as session,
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
