"""Runtime Tool subclass for imported MCP tools."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
import copy
from dataclasses import dataclass
from functools import cached_property
import math
from typing import Any, TypeVar, cast

from jsonschema import ValidationError
from mcp.shared.dispatcher import ProgressFnT
from referencing.exceptions import Unresolvable

from agentflow_core.approval_config import ApprovalConfig, validate_approval_timeout_seconds
from agentflow_core.cancellation import await_with_cancellation
from agentflow_core.catalog.reserved_parameters import reject_reserved_tool_parameters
from agentflow_core.exceptions import ToolExecutionError, ToolValidationError
from agentflow_core.integrations.failure_actions import clear_integration_transport_failures
from agentflow_core.mcp.client import StreamableHttpMcpClient
from agentflow_core.mcp.credentials import (
    McpCredentialError,
    McpCredentialRecord,
    headers_for_credential,
)
from agentflow_core.mcp.errors import (
    McpClientError,
    McpReauthRequiredError,
    McpRequestTimeoutError,
    McpTokenRefreshError,
    McpToolResultError,
)
from agentflow_core.mcp.service import McpService
from agentflow_core.mcp.session_pool import McpSessionScope
from agentflow_core.mcp.token_refresh import oauth_token_needs_refresh, refresh_oauth_credential
from agentflow_core.mcp_contract import (
    CredentialScope,
    McpServerRecord,
    McpToolConfiguration,
    credential_scope_for_auth_type,
    mcp_schema_validator,
    parse_mcp_tool_configuration,
)
from agentflow_core.models.executable import ExecutionContext
from agentflow_core.provider_catalog.directory import directory_entry_id_for_server
from agentflow_core.security.redaction import redact_text, redact_value
from agentflow_core.tool_arguments import compact_tool_schema
from agentflow_core.tools.content_trust import UNTRUSTED_EXTERNAL
from agentflow_core.tools.progress import PROGRESS_UPDATE_INTERVAL_SECONDS, ToolProgress
from agentflow_core.tools.runtime_context import ToolRuntimeContext
from agentflow_core.tools.streaming import AwaitableToolStream
from agentflow_core.tools.tool import Tool

T = TypeVar("T")

McpServerRequest = Callable[[StreamableHttpMcpClient, McpServerRecord, dict[str, str]], Awaitable[T]]


async def _mcp_runtime_placeholder() -> None:
    """Never called; McpTool overrides the execution hook."""
    raise RuntimeError("McpTool executes through _execute_live")


@dataclass(frozen=True)
class _ResolvedCredentialContext:
    """Headers plus the credential identity used to build them.

    The credential context is retained so a post-call 401 can flip the exact
    oauth credential that was used to ``needs_reauth`` and surface a scope-aware
    re-auth error.
    """

    headers: dict[str, str]
    credential: McpCredentialRecord | None
    credential_scope: CredentialScope | None


def mcp_server_identity(server: McpServerRecord) -> dict[str, str]:
    """The ``details`` keys that identify an MCP server in tool errors: its id, name, and display name."""
    return {"server_id": server.id, "server_name": server.name, "server_display_name": server.display_name}


class McpServerRequestError(Exception):
    """A request failure (one of ``MCP_SERVER_FAILURES``) attributed to the server the request was for."""

    def __init__(self, *, server: McpServerRecord, error: Exception) -> None:
        super().__init__(str(error))
        self.server = server
        self.error = error


class _McpAuthRequiredError(McpCredentialError):
    def __init__(
        self,
        *,
        server: McpServerRecord,
        reason: str,
        resume_safe: bool,
        error_type: str = "MCP_AUTH_REQUIRED",
        required_scopes: str | None = None,
    ) -> None:
        super().__init__(f"Connect {server.display_name} to continue")
        self.server = server
        self.reason = reason
        self.resume_safe = resume_safe
        self.error_type = error_type
        self.required_scopes = required_scopes

    @property
    def details(self) -> dict[str, Any]:
        return {
            "auth_type": self.server.auth_type,
            "credential_scope": credential_scope_for_auth_type(self.server.auth_type),
            "reason": self.reason,
            "resume_safe": self.resume_safe,
            **({"required_scopes": self.required_scopes} if self.required_scopes is not None else {}),
        }


MCP_SERVER_FAILURES = (
    McpReauthRequiredError,
    _McpAuthRequiredError,
    McpClientError,
    McpCredentialError,
    McpTokenRefreshError,
)
MCP_REQUEST_FAILURES = (McpServerRequestError, *MCP_SERVER_FAILURES)


def mcp_request_tool_error(
    exc: Exception,
    *,
    tool_name: str,
    inputs: dict[str, Any],
    call_id: str,
) -> ToolExecutionError:
    """Map an MCP server request failure (any ``MCP_REQUEST_FAILURES``) to a redacted tool error.

    A failure attributed to its server carries that server's identity in ``details``; only a server that could not
    be loaded leaves it out.
    """
    server_details: dict[str, Any] = {}
    if isinstance(exc, McpServerRequestError):
        server_details = mcp_server_identity(exc.server)
        exc = exc.error
    if isinstance(exc, (McpToolResultError, McpRequestTimeoutError)):
        return ToolExecutionError(
            message=redact_text(str(exc)),
            tool_name=tool_name,
            inputs=redact_value(inputs),
            execution_id=call_id,
            is_retryable=False,
            error_type="MCP_TOOL_ERROR" if isinstance(exc, McpToolResultError) else "MCP_TIMEOUT",
            details={**server_details, "content_trust": UNTRUSTED_EXTERNAL}
            if isinstance(exc, McpToolResultError)
            else server_details or None,
        )
    if isinstance(exc, McpReauthRequiredError):
        # Scope-aware so the agent can tell the user who must re-authorize.
        return ToolExecutionError(
            message=redact_text(str(exc)),
            tool_name=tool_name,
            inputs=redact_value(inputs),
            execution_id=call_id,
            is_retryable=False,
            error_type="MCP_REAUTH_REQUIRED",
            details={
                "auth_type": "oauth",
                "server_id": exc.server_id,
                "server_name": exc.server_name,
                **server_details,
                "credential_scope": exc.credential_scope,
                "reason": "reauth_required",
                "resume_safe": False,
            },
        )
    if isinstance(exc, _McpAuthRequiredError):
        return ToolExecutionError(
            message=redact_text(str(exc)),
            tool_name=tool_name,
            inputs=redact_value(inputs),
            execution_id=call_id,
            is_retryable=False,
            error_type=exc.error_type,
            details={**server_details, **exc.details},
        )
    return ToolExecutionError(
        message=redact_text(str(exc)),
        tool_name=tool_name,
        inputs=redact_value(inputs),
        execution_id=call_id,
        is_retryable=False,
        error_type="MCP_EXECUTION_ERROR",
        details=server_details or None,
    )


async def mark_mcp_request_success(*, server: McpServerRecord, runtime: ToolRuntimeContext) -> None:
    """Clear old transport failures once per successful server/turn, after semantic validation."""

    key = runtime.mcp_cache_key(server.id)
    cache = runtime.mcp_runtime_cache
    async with cache.locks.setdefault(key, asyncio.Lock()):
        if key not in cache.healthy:
            await clear_integration_transport_failures(
                user_id=runtime.identity.user_id,
                agent_id=runtime.identity.agent_id,
                entry_ids=[directory_entry_id_for_server(server)],
            )
            cache.healthy.add(key)


async def resolve_mcp_server_credentials(
    *,
    server: McpServerRecord,
    runtime: ToolRuntimeContext,
    supports_async: bool,
    tool: McpTool | None = None,
) -> _ResolvedCredentialContext:
    tenant_id = runtime.identity.tenant_id
    credential_scope = credential_scope_for_auth_type(server.auth_type)
    if credential_scope is None:
        headers = {}
        if server.tenant_context_header:
            if not tenant_id:
                raise McpCredentialError("MCP tenant context header requires a runtime tenant_id")
            headers[server.tenant_context_header] = tenant_id
        return _ResolvedCredentialContext(headers=headers, credential=None, credential_scope=None)
    continuation = runtime.oauth_continuation_authority
    has_continuation = continuation is not None and continuation.permits_context(runtime, server.id)
    if server.auth_type == "oauth" and (
        runtime.client.automated
        or runtime.client.goal_unattended
        or supports_async
        or (not runtime.client.interactive and not has_continuation)
    ):
        raise _McpAuthRequiredError(
            server=server,
            reason="interactive_only",
            resume_safe=False,
            error_type="MCP_INTERACTIVE_AUTH_REQUIRED",
        )
    user_id = runtime.identity.user_id
    if credential_scope == "user" and not user_id:
        raise McpCredentialError("User-scoped MCP credentials require a runtime user_id")

    cache = runtime.mcp_runtime_cache
    key = runtime.mcp_cache_key(server.id)
    # Only this adapter populates the turn's credential snapshots, from the service or
    # a refresh. The execution cache only needs to know their grant identity.
    credential = cast(
        McpCredentialRecord | None,
        await cache.resolve(
            cache.credentials,
            key,
            lambda: McpService.get_runtime_credential(
                server_id=server.id,
                credential_scope=credential_scope,
                user_id=user_id if credential_scope == "user" else None,
            ),
        ),
    )
    if credential is None:
        if server.auth_type == "oauth":
            raise _McpAuthRequiredError(
                server=server,
                reason="missing_credential",
                resume_safe=True,
            )
        raise McpCredentialError(f"MCP {credential_scope} credential is not configured for server '{server.name}'")
    if (
        server.auth_type == "oauth"
        and not runtime.client.interactive
        and (continuation is None or not continuation.permits_credential(credential))
    ):
        raise _McpAuthRequiredError(
            server=server, reason="interactive_only", resume_safe=False, error_type="MCP_INTERACTIVE_AUTH_REQUIRED"
        )
    if credential.auth_type != server.auth_type:
        raise McpCredentialError(f"MCP credential auth type does not match server '{server.name}' auth method")

    # A grant already flipped to needs_reauth must surface the scope-aware
    # reauth signal regardless of token expiry, not a generic
    # credential-inactive error.
    if credential.auth_type == "oauth" and credential.status == "needs_reauth":
        raise McpReauthRequiredError(
            server_id=server.id,
            server_name=server.name,
            credential_scope=credential_scope,
        )

    if credential.auth_type == "oauth":
        if not user_id:
            raise McpCredentialError("OAuth credentials require a runtime user_id")
        if credential.oauth_grant_id is None:
            raise McpCredentialError("OAuth credential is missing its grant identity")
        if tool is not None:
            grant_id = credential.oauth_grant_id
            access = await cache.resolve(
                cache.access,
                key,
                lambda: McpService.user_tool_access_snapshot(
                    server_id=server.id,
                    user_id=user_id,
                    credential_grant_id=grant_id,
                ),
            )
            if (tool.mcp_config.remote_tool_name, tool.mcp_config.tool_digest) not in access:
                raise _McpAuthRequiredError(
                    server=server,
                    reason="tool_not_available",
                    resume_safe=False,
                    error_type="MCP_TOOL_NOT_AVAILABLE",
                )

    # Proactively refresh oauth credentials at/near expiry before building
    # headers. The locked refresh is safe alongside the background worker and
    # other request-path refreshes; a needs_reauth row surfaces here instead
    # of failing the remote call with a stale token.
    if credential.auth_type == "oauth" and oauth_token_needs_refresh(credential):
        cache.invalidate_credentials(key)
        credential = await refresh_oauth_credential(
            server=server,
            credential=credential,
            reason="runtime_pre_call",
        )
        cache.credentials[key] = credential

    headers = headers_for_credential(
        credential,
        credential_scope=credential_scope,
        supports_async=supports_async,
        tenant_id=tenant_id,
        tenant_context_header=server.tenant_context_header,
    )
    return _ResolvedCredentialContext(
        headers=headers,
        credential=credential,
        credential_scope=credential_scope,
    )


async def _handle_mcp_call_error(
    exc: McpClientError,
    *,
    server: McpServerRecord,
    resolved: _ResolvedCredentialContext,
) -> None:
    """React to an MCP call error before it propagates.

    A 401 while using an oauth credential means the access token is dead even
    though we just (re)built it — flip the credential to ``needs_reauth`` and
    raise a scope-aware ``McpReauthRequiredError``. A 403 is a permissions
    decision, not a dead token, so the status is left untouched and the
    generic error path handles it.
    """
    if exc.status_code == 403 and exc.required_scopes is not None:
        raise _McpAuthRequiredError(
            server=server,
            reason="insufficient_scope",
            resume_safe=True,
            error_type="MCP_SCOPE_STEP_UP_REQUIRED",
            required_scopes=exc.required_scopes,
        )
    if resolved.credential is None or resolved.credential.auth_type != "oauth" or exc.status_code != 401:
        return

    if resolved.credential.oauth_grant_id is None:
        raise McpCredentialError("OAuth credential is missing its grant identity")
    marked = await McpService.set_oauth_grant_needs_reauth(
        server_id=server.id,
        credential_id=resolved.credential.id,
        oauth_grant_id=resolved.credential.oauth_grant_id,
    )
    if not marked:
        return
    raise McpReauthRequiredError(
        server_id=server.id,
        server_name=server.name,
        credential_scope=resolved.credential.credential_scope,
    )


async def request_mcp_server(
    request: McpServerRequest[T],
    *,
    server: McpServerRecord,
    runtime: ToolRuntimeContext,
    execution_timeout: float | None,
    supports_async: bool = False,
    tool: McpTool | None = None,
    client: StreamableHttpMcpClient | None = None,
) -> T:
    """Execute a server request with the same auth, deadlines, refresh and error contracts for tools and resources."""
    try:
        async with asyncio.timeout(execution_timeout):
            resolved = await resolve_mcp_server_credentials(
                server=server, runtime=runtime, supports_async=supports_async, tool=tool
            )
            scope = None
            if runtime.identity.tenant_id and runtime.identity.user_id and runtime.conversation.conversation_id:
                scope = McpSessionScope(
                    runtime.identity.tenant_id,
                    runtime.identity.user_id,
                    runtime.conversation.conversation_id,
                    runtime.identity.agent_id,
                    server.id,
                )
            client = (
                client
                if client is not None
                else StreamableHttpMcpClient(
                    session_scope=scope, credential_id=resolved.credential.id if resolved.credential else ""
                )
            )
            try:
                return await request(client, server, resolved.headers)
            except McpClientError as exc:
                runtime.mcp_runtime_cache.healthy.discard(runtime.mcp_cache_key(server.id))
                if exc.status_code in {401, 403}:
                    runtime.mcp_runtime_cache.invalidate_credentials(runtime.mcp_cache_key(server.id))
                credential = resolved.credential
                if exc.status_code != 401 or credential is None or not credential.refreshable:
                    await _handle_mcp_call_error(exc, server=server, resolved=resolved)
                    raise
                # HTTP 401 rejects authorization before tool execution; replay
                # exactly once after refreshing, including for write tools.
                refreshed = await refresh_oauth_credential(server=server, credential=credential, reason="runtime_401")
                runtime.mcp_runtime_cache.credentials[runtime.mcp_cache_key(server.id)] = refreshed
                resolved = _ResolvedCredentialContext(
                    credential=refreshed,
                    credential_scope=resolved.credential_scope,
                    headers=headers_for_credential(
                        refreshed,
                        credential_scope=refreshed.credential_scope,
                        supports_async=supports_async,
                        tenant_id=runtime.identity.tenant_id,
                        tenant_context_header=server.tenant_context_header,
                    ),
                )
                try:
                    return await request(client, server, resolved.headers)
                except McpClientError as retry_error:
                    await _handle_mcp_call_error(retry_error, server=server, resolved=resolved)
                    raise
    except TimeoutError as exc:
        raise McpServerRequestError(server=server, error=McpRequestTimeoutError()) from exc
    except MCP_SERVER_FAILURES as exc:
        raise McpServerRequestError(server=server, error=exc) from exc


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
        approval_timeout: int | None = None,
        tags: list[str] | None = None,
        group: str | None = "MCP",
        icon: str | None = "plug-2",
        icon_color: str | None = None,
        icon_variant: str | None = None,
        animation_type: str | None = None,
        timeline_source: str | None = "mcp",
        show_in_timeline: bool = True,
        show_in_panel: bool = False,
        evictable: bool = False,
        auth: str | None = None,
        supports_async: bool = False,
        runtime_visibility: str | None = None,
        execution_timeout: float = 30.0,
        client: StreamableHttpMcpClient | None = None,
    ) -> None:
        if (
            isinstance(execution_timeout, bool)
            or not isinstance(execution_timeout, int | float)
            or execution_timeout <= 0
        ):
            raise ValueError("MCP execution_timeout must be a positive number")
        approval_timeout = validate_approval_timeout_seconds(
            approval_timeout,
            field_name="MCP approval_timeout",
        )
        if isinstance(mcp_config, McpToolConfiguration):
            self.mcp_config = mcp_config
        else:
            self.mcp_config = parse_mcp_tool_configuration({"mcp": mcp_config})
        self._mcp_client = client
        approval_config = ApprovalConfig(enabled=True, timeout_seconds=approval_timeout) if require_approval else None
        # MCP parameter names are remote-owned; AgentFlow reserves only its execution controls, so a remote tool
        # that declares one cannot receive its own argument and is refused.
        reject_reserved_tool_parameters(name, self.mcp_config.input_schema)
        self._mcp_input_schema = self.mcp_config.input_schema
        # Compile the remote schemas once, here at load where the configuration already passed check_schema: the
        # metaschema check and validator construction must not repeat on every call (CONN-3/per-call-validator).
        self._input_validator = mcp_schema_validator(self._mcp_input_schema)
        self._argument_validator = mcp_schema_validator({**self._mcp_input_schema, "required": []})
        output_schema = self.mcp_config.output_schema
        self._output_validator = mcp_schema_validator(output_schema) if output_schema is not None else None
        super().__init__(
            name=name,
            description=description or "",
            label=label,
            func=_mcp_runtime_placeholder,
            function_code=None,
            tags=tags,
            group=group,
            icon=icon,
            icon_color=icon_color,
            icon_variant=icon_variant,
            animation_type=animation_type,
            secure_execution=False,
            execution_timeout=execution_timeout,
            approval_config=approval_config,
            timeline_source=timeline_source,
            source="mcp_server",
            show_in_timeline=show_in_timeline,
            show_in_panel=show_in_panel,
            evictable=evictable,
            auth=auth,
            supports_async=supports_async,
            runtime_visibility=runtime_visibility,
            timeout=float(execution_timeout),
        )

    @property
    def returns_external_content(self) -> bool:
        """Every result is written by an external service, so it marks the conversation as untrusted content."""
        return True

    @cached_property
    def _openai_parameters_schema(self) -> dict[str, Any]:
        """Expose the remote JSON Schema without losing MCP-owned constraints."""
        schema = copy.deepcopy(self._mcp_input_schema)
        properties = schema.setdefault("properties", {})
        if isinstance(properties, dict) and self.supports_async:
            properties["blocking"] = {
                "type": "boolean",
                "description": (
                    "Whether to wait for this tool result in the current turn. Set false to run in background."
                ),
                "default": True,
            }
        return compact_tool_schema(schema)

    def _eval_environment_arguments(self, validated_args: dict[str, Any]) -> dict[str, Any]:
        """Hydrate MCP defaults from its JSON Schema, not the no-arg placeholder."""
        eval_environment_arguments = dict(validated_args)
        properties = self._mcp_input_schema.get("properties")
        if not isinstance(properties, dict):
            return eval_environment_arguments
        for name, property_schema in properties.items():
            if (
                name not in eval_environment_arguments
                and isinstance(property_schema, dict)
                and "default" in property_schema
            ):
                eval_environment_arguments[name] = copy.deepcopy(property_schema["default"])
        return eval_environment_arguments

    def _parse_and_validate_input(self, input: str | dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        args = super()._parse_and_validate_input(input, **kwargs)
        return self.validate_parameters(args)

    def validate_argument_value(self, name: str, value: Any) -> Any:
        """``value`` once argument ``name`` of the remote schema accepts it, checked as remote validation checks it."""
        properties = self._mcp_input_schema.get("properties")
        if not isinstance(properties, dict) or name not in properties:
            raise ValueError(f"tool '{self.name}' has no argument '{name}'")
        try:
            self._argument_validator.validate({name: value})
        except (ValidationError, Unresolvable) as exc:
            raise ValueError(
                exc.message if isinstance(exc, ValidationError) else "schema references must resolve locally"
            ) from exc
        return copy.deepcopy(value)

    def validate_parameters(self, args: dict[str, Any]) -> dict[str, Any]:
        """Validate remote JSON keys directly, without Python field names or coercion."""
        try:
            self._input_validator.validate(args)
        except (ValidationError, Unresolvable) as exc:
            path = ".".join(str(part) for part in exc.path) if isinstance(exc, ValidationError) else ""
            location = f" at {path}" if path else ""
            reason = exc.message if isinstance(exc, ValidationError) else "schema references must resolve locally"
            message = f"MCP tool '{self.name}' arguments failed schema validation{location}: {reason}"
            raise ToolValidationError(
                message=redact_text(message),
                tool_name=self.name,
                details={"inputs": redact_value(args)},
                execution_id=f"validate_{self.name}",
            ) from exc
        return args

    async def _resolve_server(self, *, runtime: ToolRuntimeContext) -> McpServerRecord:

        cache = runtime.mcp_runtime_cache

        async def load():
            server = await McpService.get_server(self.mcp_config.server_id)
            if server is None:
                raise McpCredentialError(f"MCP server '{self.mcp_config.server_id}' was not found")
            return server

        server = await cache.resolve(cache.servers, runtime.mcp_cache_key(self.mcp_config.server_id), load)
        if not server.available:
            raise McpServerRequestError(
                server=server, error=McpCredentialError(f"MCP server '{server.name}' is not available")
            )
        return server

    async def request_server(
        self,
        request: McpServerRequest[T],
        *,
        runtime: ToolRuntimeContext,
        execution_timeout: float | None,
    ) -> T:
        """Resolve and execute one request; None delegates its deadline to the calling execution owner."""
        server: McpServerRecord | None = None
        try:
            async with asyncio.timeout(execution_timeout):
                server = await self._resolve_server(runtime=runtime)
                return await request_mcp_server(
                    request,
                    server=server,
                    runtime=runtime,
                    tool=self,
                    execution_timeout=None,
                    supports_async=self.supports_async,
                    client=self._mcp_client,
                )
        except TimeoutError as exc:
            error = McpRequestTimeoutError()
            if server is not None:
                raise McpServerRequestError(server=server, error=error) from exc
            raise error from exc

    def _validate_output(self, payload: dict[str, Any], context: ExecutionContext) -> None:
        validator = self._output_validator
        if validator is None:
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
            validator.validate(structured)
        except (ValidationError, Unresolvable) as exc:
            reason = exc.message if isinstance(exc, ValidationError) else "schema references must resolve locally"
            raise ToolExecutionError(
                message=redact_text(f"MCP tool '{self.name}' output failed schema validation: {reason}"),
                tool_name=self.name,
                inputs={},
                execution_id=context.call_id,
                is_retryable=False,
                error_type="MCP_OUTPUT_SCHEMA_INVALID",
                details={"output": redact_value(structured)},
            ) from exc

    async def _execute_call(
        self,
        validated_args: dict[str, Any],
        context: ExecutionContext,
        runtime: ToolRuntimeContext,
        *,
        call_timeout: float,
        progress_callback: ProgressFnT,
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

            async def call(client: StreamableHttpMcpClient, server: McpServerRecord, headers: dict[str, str]) -> Any:
                result = await client.call_tool(
                    server.endpoint_url,
                    remote_tool_name=self.mcp_config.remote_tool_name,
                    arguments=validated_args,
                    approved_input_schema=self.mcp_config.input_schema,
                    headers=headers,
                    progress_callback=progress_callback,
                )
                self._validate_output(result, context)
                await mark_mcp_request_success(server=server, runtime=runtime)
                return {"type": "mcp_tool_result", "result": result, "content_trust": UNTRUSTED_EXTERNAL}

            async def _execute_mcp_call() -> Any:
                return await self.request_server(call, runtime=runtime, execution_timeout=None)

            return await await_with_cancellation(
                _execute_mcp_call(),
                cancellation_token=context.cancellation_token,
                call_id=context.call_id,
                timeout=call_timeout,
            )
        except (ToolExecutionError, ToolValidationError):
            raise
        except TimeoutError as exc:
            raise mcp_request_tool_error(
                McpRequestTimeoutError(), tool_name=self.name, inputs=validated_args, call_id=context.call_id
            ) from exc
        except MCP_REQUEST_FAILURES as exc:
            raise mcp_request_tool_error(
                exc,
                tool_name=self.name,
                inputs=validated_args,
                call_id=context.call_id,
            ) from exc

    async def _execute_live(
        self,
        validated_args: dict[str, Any],
        context: ExecutionContext,
        runtime: ToolRuntimeContext,
        *,
        call_timeout: float,
    ) -> AwaitableToolStream:
        async def stream() -> AsyncIterator[Any]:
            # Notifications are advisory. Keep only the latest pending update so
            # a fast remote producer cannot accumulate an unbounded event queue.
            updates: asyncio.Queue[ToolProgress] = asyncio.Queue(maxsize=1)
            last_progress = -math.inf

            async def publish(progress: float, total: float | None, message: str | None) -> None:
                nonlocal last_progress
                if not math.isfinite(progress) or progress < 0 or progress <= last_progress:
                    return
                if total is not None and (not math.isfinite(total) or total < progress):
                    return
                last_progress = progress
                payload = ToolProgress.model_validate(
                    {
                        "phase": "Running remote tool",
                        "status": redact_text(message) if message is not None else None,
                        "progress": progress,
                        "total": total,
                        "content_trust": UNTRUSTED_EXTERNAL,
                    }
                )
                if updates.full():
                    updates.get_nowait()
                updates.put_nowait(payload)

            work = asyncio.create_task(
                self._execute_call(
                    validated_args, context, runtime, call_timeout=call_timeout, progress_callback=publish
                )
            )
            next_update: asyncio.Task[ToolProgress] | None = None
            pending: ToolProgress | None = None
            last_emitted = -math.inf
            loop = asyncio.get_running_loop()
            try:
                while not work.done():
                    next_update = asyncio.create_task(updates.get())
                    done, _ = await asyncio.wait({work, next_update}, return_when=asyncio.FIRST_COMPLETED)
                    if next_update in done:
                        pending = next_update.result()
                        now = loop.time()
                        if now - last_emitted >= PROGRESS_UPDATE_INTERVAL_SECONDS:
                            yield pending
                            pending = None
                            last_emitted = now
                    else:
                        next_update.cancel()
                        with suppress(asyncio.CancelledError):
                            await next_update
                    next_update = None
                while not updates.empty():
                    pending = updates.get_nowait()
                if pending is not None:
                    yield pending
                yield await work
            finally:
                for task in (next_update, work):
                    if task is not None and not task.done():
                        task.cancel()
                    if task is not None:
                        with suppress(asyncio.CancelledError, Exception):
                            await task

        return AwaitableToolStream(stream)
