"""Runtime Tool subclass for imported MCP tools."""

from __future__ import annotations

import asyncio
from typing import Any

from jsonschema import ValidationError
from jsonschema.validators import validator_for

from framework.cancellation import await_with_cancellation
from framework.exceptions import ToolExecutionError, ToolValidationError
from framework.mcp.client import McpClientError, StreamableHttpMcpClient
from framework.mcp.credentials import McpCredentialError, choose_credential_scope, headers_for_credential
from framework.mcp.models import (
    McpServerRecord,
    McpToolConfiguration,
    parse_mcp_tool_configuration,
    validate_credential_scope_allowed,
)
from framework.models.executable import ExecutionContext
from framework.security.redaction import redact_text, redact_value
from framework.tools.clean_validation import parse_tool_input_to_args
from framework.tools.tool import (
    _UNSET,
    FRAMEWORK_SCHEMA_EXCLUDED_PARAM_NAMES,
    RESERVED_TOOL_EXECUTION_PARAM_NAMES,
    Tool,
    _Sentinel,
    _strip_framework_injected_params_from_schema,
)


async def _mcp_runtime_placeholder() -> None:
    """Never called; McpTool overrides the execution hook."""
    raise RuntimeError("McpTool executes through _execute_with_retry")


class McpTool(Tool):
    """AgentFlow-native executable facade over an MCP server tool."""

    def __init__(
        self,
        *,
        name: str,
        description: str | None,
        mcp_config: McpToolConfiguration | dict[str, Any],
        label: str | None = None,
        require_approval: bool = True,
        tags: list[str] | None = None,
        group: str | None = "MCP",
        icon: str | None = "plug",
        icon_type: str | None = None,
        icon_color: str | None = None,
        icon_variant: str | None = None,
        animation_type: str | None = None,
        source_type: str | None = "mcp",
        show_in_timeline: bool = True,
        show_in_panel: bool = False,
        evictable: bool = False,
        auth: str | None = None,
        supports_async: bool = False,
        execution_timeout: float = 30.0,
        client: StreamableHttpMcpClient | None = None,
    ) -> None:
        from framework.models.approval_models import ApprovalConfig

        if (
            isinstance(execution_timeout, bool)
            or not isinstance(execution_timeout, int | float)
            or execution_timeout <= 0
        ):
            raise ValueError("MCP execution_timeout must be a positive number")
        if isinstance(mcp_config, McpToolConfiguration):
            self.mcp_config = mcp_config
        else:
            self.mcp_config = parse_mcp_tool_configuration({"mcp": mcp_config})
        self._mcp_client = client or StreamableHttpMcpClient(
            timeout_seconds=float(execution_timeout),
            read_timeout_seconds=float(execution_timeout),
        )
        approval_config = (
            ApprovalConfig(enabled=True, timeout_seconds=300, auto_approve_after_success=0)
            if require_approval
            else None
        )
        self._mcp_input_schema = _strip_framework_injected_params_from_schema(self.mcp_config.input_schema)
        super().__init__(
            name=name,
            description=description or "",
            label=label,
            func=_mcp_runtime_placeholder,
            function_code=None,
            tags=tags,
            group=group,
            icon=icon,
            icon_type=icon_type,
            icon_color=icon_color,
            icon_variant=icon_variant,
            animation_type=animation_type,
            secure_execution=False,
            execution_timeout=execution_timeout,
            approval_config=approval_config,
            source_type=source_type,
            show_in_timeline=show_in_timeline,
            show_in_panel=show_in_panel,
            evictable=evictable,
            auth=auth,
            supports_async=supports_async,
            args_schema=self._mcp_input_schema,
            timeout=float(execution_timeout),
        )
        self.persistent_tool_type = "mcp"

    def _parse_and_validate_input(self, input: str | dict[str, Any]) -> dict[str, Any]:
        args = dict(parse_tool_input_to_args(tool_name=self.name, raw_input=input))
        for param_name in FRAMEWORK_SCHEMA_EXCLUDED_PARAM_NAMES:
            args.pop(param_name, None)
        validated_args = super()._parse_and_validate_input(args)
        schema = self._mcp_input_schema
        validator_cls = validator_for(schema)
        validator_cls.check_schema(schema)
        validator = validator_cls(schema)
        errors = sorted(validator.iter_errors(validated_args), key=lambda error: list(error.path))
        if errors:
            first = errors[0]
            path = ".".join(str(part) for part in first.path)
            location = f" at {path}" if path else ""
            message = f"MCP tool '{self.name}' arguments failed schema validation{location}: {first.message}"
            raise ToolValidationError(
                message=redact_text(message),
                tool_name=self.name,
                details={"inputs": redact_value(validated_args)},
                execution_id=f"validate_{self.name}",
            )
        for param_name in RESERVED_TOOL_EXECUTION_PARAM_NAMES:
            validated_args.pop(param_name, None)
        return validated_args

    async def _resolve_server(self) -> McpServerRecord:
        from framework.mcp.service import McpService

        server = await McpService.get_server(self.mcp_config.server_id)
        if server is None:
            raise McpCredentialError(f"MCP server '{self.mcp_config.server_id}' was not found")
        if server.status != "active":
            raise McpCredentialError(f"MCP server '{server.name}' is not active")
        return server

    @staticmethod
    def _explicit_user_credential_requested(runtime_kwargs: dict[str, Any] | None) -> bool:
        if runtime_kwargs is None or "mcp_use_user_credential" not in runtime_kwargs:
            return False
        value = runtime_kwargs["mcp_use_user_credential"]
        if not isinstance(value, bool):
            raise McpCredentialError("mcp_use_user_credential must be a boolean")
        return value

    async def _resolve_headers(
        self,
        *,
        server: McpServerRecord,
        context: ExecutionContext,
        runtime_kwargs: dict[str, Any] | None,
    ) -> dict[str, str]:
        explicit_user_credential = self._explicit_user_credential_requested(runtime_kwargs)
        credential_scope = choose_credential_scope(
            policy=self.mcp_config.credential_scope_policy,
            explicit_user_credential=explicit_user_credential,
        )
        validate_credential_scope_allowed(
            credential_scope=credential_scope,
            allowed_credential_scopes=server.allowed_credential_scopes,
        )
        if credential_scope == "user" and not context.user_id:
            raise McpCredentialError("User-scoped MCP credentials require a runtime user_id")

        from framework.mcp.service import McpService

        credential = await McpService.get_runtime_credential(
            server_id=server.id,
            credential_scope=credential_scope,
            user_id=context.user_id if credential_scope == "user" else None,
        )
        if credential is None:
            raise McpCredentialError(f"MCP {credential_scope} credential is not configured for server '{server.name}'")
        return headers_for_credential(
            credential,
            credential_scope=credential_scope,
            supports_async=self.supports_async,
            tenant_id=context.tenant_id,
            tenant_context_header=server.tenant_context_header,
        )

    def _validate_output(self, payload: dict[str, Any], context: ExecutionContext) -> None:
        output_schema = self.mcp_config.output_schema
        if output_schema is None:
            return
        structured = payload.get("structuredContent")
        if structured is None:
            raise ToolExecutionError(
                message=f"MCP tool '{self.name}' declared output_schema but returned no structuredContent",
                tool_name=self.name,
                inputs={},
                execution_id=context.call_id,
                is_retryable=False,
                error_type="MCP_OUTPUT_SCHEMA_MISSING",
            )
        try:
            validator_cls = validator_for(output_schema)
            validator_cls.check_schema(output_schema)
            validator_cls(output_schema).validate(structured)
        except ValidationError as exc:
            raise ToolExecutionError(
                message=redact_text(f"MCP tool '{self.name}' output failed schema validation: {exc.message}"),
                tool_name=self.name,
                inputs={},
                execution_id=context.call_id,
                is_retryable=False,
                error_type="MCP_OUTPUT_SCHEMA_INVALID",
                details={"output": redact_value(structured)},
            ) from exc

    async def _execute_with_retry(
        self,
        validated_args: dict[str, Any],
        context: ExecutionContext,
        runtime_kwargs: dict[str, Any] | None = None,
        execution_timeout_override: float | None | _Sentinel = _UNSET,
    ) -> Any:
        if self.mcp_config.catalog_status != "active":
            raise ToolExecutionError(
                message=f"MCP tool '{self.name}' catalog status is {self.mcp_config.catalog_status}",
                tool_name=self.name,
                inputs=redact_value(validated_args),
                execution_id=context.call_id,
                is_retryable=False,
                error_type="MCP_CATALOG_INACTIVE",
            )
        try:
            timeout_seconds = self._effective_execution_timeout(execution_timeout_override)

            async def _execute_mcp_call() -> Any:
                server = await self._resolve_server()
                headers = await self._resolve_headers(server=server, context=context, runtime_kwargs=runtime_kwargs)
                result = await self._mcp_client.call_tool(
                    server.endpoint_url,
                    remote_tool_name=self.mcp_config.remote_tool_name,
                    arguments=validated_args,
                    headers=headers,
                )
                self._validate_output(result, context)
                return result

            return await await_with_cancellation(
                _execute_mcp_call(),
                cancellation_token=context.cancellation_token,
                call_id=context.call_id,
                timeout=timeout_seconds,
            )
        except (ToolExecutionError, ToolValidationError):
            raise
        except asyncio.TimeoutError as exc:
            raise ToolExecutionError(
                message=f"MCP tool '{self.name}' timed out after {timeout_seconds} seconds",
                tool_name=self.name,
                inputs=redact_value(validated_args),
                execution_id=context.call_id,
                is_retryable=False,
                error_type="MCP_TIMEOUT",
                details={"timeout_seconds": timeout_seconds},
            ) from exc
        except (McpClientError, McpCredentialError, ValueError, TypeError) as exc:
            raise ToolExecutionError(
                message=redact_text(str(exc)),
                tool_name=self.name,
                inputs=redact_value(validated_args),
                execution_id=context.call_id,
                is_retryable=False,
                error_type="MCP_EXECUTION_ERROR",
            ) from exc
