"""Connection-only capabilities for assigned OAuth tools hidden by authentication.

Provider tool schemas stay hidden until the user's grant discovers them. These
capabilities only request a connection; they never execute a provider operation.
"""

from __future__ import annotations

from typing import Any

from framework.context.tool_context import get_auth_principal
from framework.exceptions import ToolExecutionError
from framework.execution.runtime_context import RuntimeContext
from framework.execution.scoped_runtime import runtime_resource_is_enabled
from framework.mcp.models import McpServerRecord
from framework.mcp.runtime_tool import McpTool
from framework.mcp.service import McpService
from framework.tools.runtime_context import ToolRuntimeContext
from framework.tools.tool import Tool
from framework.tools.tool_manager import ToolManager


class McpConnectionPromptTool(Tool):
    """An ephemeral, provider-level connection request with no tool arguments."""

    def __init__(self, server: McpServerRecord, *, assigned_tool_name: str) -> None:
        self.server_id = server.id
        self.assigned_tool_name = assigned_tool_name

        async def request_connection(*, runtime: ToolRuntimeContext) -> dict[str, str]:
            server_now = await McpService.get_server(self.server_id)
            if (
                not runtime.identity.user_id
                or not runtime.client.interactive
                or runtime.client.automated
                or runtime.client.goal_unattended
                or server_now is None
                or server_now.status != "active"
                or server_now.auth_type != "oauth"
                or not runtime_resource_is_enabled(
                    get_auth_principal(),
                    resource_type="mcp_server",
                    resource_id=self.server_id,
                    resource_name=server_now.name,
                )
            ):
                raise ToolExecutionError(
                    message="This MCP connection is unavailable in the current context",
                    tool_name=self.name,
                    inputs={},
                    execution_id=runtime.execution.call_id,
                    error_type="MCP_TOOL_NOT_AVAILABLE",
                    is_retryable=False,
                )
            credential = await McpService.get_runtime_credential(
                server_id=self.server_id,
                credential_scope="user",
                user_id=runtime.identity.user_id,
            )
            if credential is not None and credential.status == "active":
                return {"status": "connected", "message": "Connection is active. Recheck available tools."}
            if credential is not None and credential.status == "disabled":
                raise ToolExecutionError(
                    message="This MCP credential is disabled",
                    tool_name=self.name,
                    inputs={},
                    execution_id=runtime.execution.call_id,
                    error_type="MCP_TOOL_NOT_AVAILABLE",
                    is_retryable=False,
                )
            reauth = credential is not None and credential.status == "needs_reauth"
            raise ToolExecutionError(
                message=f"Connect {server_now.display_name} to continue",
                tool_name=self.name,
                inputs={},
                execution_id=runtime.execution.call_id,
                error_type="MCP_REAUTH_REQUIRED" if reauth else "MCP_AUTH_REQUIRED",
                is_retryable=False,
                details={
                    "auth_type": "oauth",
                    "credential_scope": "user",
                    "reason": "reauth_required" if reauth else "missing_credential",
                    "resume_safe": True,
                    "server_id": self.server_id,
                    "server_name": server_now.name,
                },
            )

        super().__init__(
            name=f"connect_mcp_{server.id.replace('-', '')}",
            label=f"Connect {server.display_name}",
            description=(
                f"Request a connection to {server.display_name} when the user's request needs that integration. "
                f"{server.description or ''} "
                "Shows a connection card and does not execute any provider operation. "
                "The user must connect and select Retry before continuing."
            ),
            func=request_connection,
            secure_execution=False,
            strict_runtime_contract=True,
            show_prompt_to_user=True,
            icon="plug-2",
            timeline_source="mcp",
        )


async def add_mcp_connection_prompts(
    *,
    manager: ToolManager,
    selected_definitions: list[dict[str, Any]],
    visible_names: set[str],
    user_id: str | None,
    request_context: RuntimeContext,
) -> list[dict[str, Any]]:
    """Use two batch reads for N selected tools, with no provider I/O."""
    if (
        not user_id
        or not request_context.interactive_client
        or request_context.automated
        or request_context.goal_unattended
    ):
        return []
    candidate_names: dict[str, list[str]] = {}
    for definition in selected_definitions:
        name = definition["function"]["name"]
        runtime_name = manager.resolve_tool_name(name)
        tool = manager.get_tool(runtime_name)
        if (
            isinstance(tool, McpTool)
            and not tool.supports_async
            and runtime_name not in visible_names
            and tool.mcp_config.catalog_status == "active"
        ):
            candidate_names.setdefault(tool.mcp_config.server_id, []).append(runtime_name)
    if not candidate_names:
        return []
    servers = [
        server
        for server in await McpService.list_servers()
        if server.id in candidate_names and server.status == "active" and server.auth_type == "oauth"
    ]
    if not servers:
        return []
    summaries = await McpService.list_visible_credential_summaries_by_server(
        server_ids=[server.id for server in servers],
        user_id=user_id,
    )
    prompts = []
    for server in servers:
        own = next(
            (item for item in summaries[server.id] if item.user_id == user_id and item.credential_scope == "user"), None
        )
        if own is not None and own.status != "needs_reauth":
            continue
        prompt = McpConnectionPromptTool(server, assigned_tool_name=min(candidate_names[server.id]))
        manager.replace_tool(prompt)
        prompts.append(prompt.name)
    return manager.get_filtered_tool_definitions(tool_filter=prompts) if prompts else []
