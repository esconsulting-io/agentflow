"""MCP protocol server shared by every exposed agent.

One low-level ``Server`` handles all agents: each request carries its :class:`AgentMcpRequestContext` (stashed on
the ASGI scope by the route), so the tool list, server name, and instructions are per agent. The transport runs
in stateless Streamable HTTP mode, so no session affinity is needed across API replicas.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import json
import time
from typing import Any

import jsonschema
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.models import InitializationOptions
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
import mcp_types as types
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

from agentflow_core.app.mcp_server.context import (
    AgentMcpRequestContext,
    bind_agent_mcp_runtime,
    current_agent_mcp_context,
    resolve_agent_mcp_context,
)
from agentflow_core.app.mcp_server.tools import TOOL_HANDLERS, AgentMcpToolError, tool_definition, visible_tool_names
from agentflow_core.exceptions import ToolError
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.json_types import JsonObject

logger = get_logger()

AGENT_PROMPT_NAME = "agent-system-prompt"


class AgentMcpServer(Server[Any]):
    """Low-level MCP server whose legacy and modern discovery identify the exposed agent."""

    def create_initialization_options(
        self,
        notification_options: NotificationOptions | None = None,
        experimental_capabilities: dict[str, JsonObject] | None = None,
        extensions: dict[str, JsonObject] | None = None,
    ) -> InitializationOptions:
        options = super().create_initialization_options(notification_options, experimental_capabilities, extensions)
        context = current_agent_mcp_context()
        if context is None:
            return options
        instructions = context.exposure.instructions or (context.agent.description or None)
        return options.model_copy(update={"server_name": context.exposure.server_name, "instructions": instructions})

    @property
    def server_info(self) -> types.Implementation:
        info = super().server_info
        context = current_agent_mcp_context()
        return info if context is None else info.model_copy(update={"name": context.exposure.server_name})

    @property
    def server_info_stamp(self) -> JsonObject:
        # The SDK's default caches identity globally; this server serves multiple agents.
        return self.server_info.model_dump(by_alias=True, mode="json", exclude_none=True)


def _error_result(message: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=message)], is_error=True)


def build_agent_mcp_server() -> AgentMcpServer:
    def context(ctx: ServerRequestContext[Any]) -> AgentMcpRequestContext:
        resolved = resolve_agent_mcp_context(ctx.request)
        bind_agent_mcp_runtime(resolved)
        return resolved

    async def list_tools(
        ctx: ServerRequestContext[Any], _params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=[tool_definition(name) for name in visible_tool_names(context(ctx))])

    async def call_tool(ctx: ServerRequestContext[Any], params: types.CallToolRequestParams) -> types.CallToolResult:
        request_context = context(ctx)
        name, arguments = params.name, params.arguments if params.arguments is not None else {}
        if name not in visible_tool_names(request_context):
            return _error_result(f"Unknown tool: {name}")
        try:
            jsonschema.validate(arguments, tool_definition(name).input_schema)
        except jsonschema.ValidationError as exc:
            return _error_result(f"Input validation error: {redact_text(exc.message, max_chars=1000)}")
        started = time.perf_counter()
        outcome = "ok"
        try:
            result = await TOOL_HANDLERS[name](request_context, arguments)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=json.dumps(result))],
                structured_content=result,
                is_error=False,
            )
        except AgentMcpToolError as exc:
            outcome = "tool_error"
            return _error_result(str(exc))
        except ToolError as exc:
            outcome = "tool_error"
            return _error_result(redact_text(str(exc), max_chars=1000))
        except Exception as exc:  # noqa: BLE001 - MCP clients get a generic error; details are logged redacted.
            outcome = "internal_error"
            logger.error(
                f"Agent MCP tool {name} failed: {redact_text(str(exc), max_chars=500)}",
                event="agent_mcp.tool_call.failed",
                data={"tool": name, "agent_id": request_context.agent_id, "tenant": request_context.tenant},
                exc_info=True,
            )
            return _error_result(f"{name} failed due to an internal error.")
        finally:
            logger.info(
                f"Agent MCP tool call {name} ({outcome})",
                event="agent_mcp.tool_call",
                data={
                    "tool": name,
                    "outcome": outcome,
                    "agent_id": request_context.agent_id,
                    "tenant": request_context.tenant,
                    "client_id": request_context.client_id,
                    "grant_id": request_context.grant_id,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                },
            )

    async def list_prompts(
        ctx: ServerRequestContext[Any], _params: types.PaginatedRequestParams | None
    ) -> types.ListPromptsResult:
        if "get_prompt" not in visible_tool_names(context(ctx)):
            return types.ListPromptsResult(prompts=[])
        return types.ListPromptsResult(
            prompts=[
                types.Prompt(
                    name=AGENT_PROMPT_NAME,
                    title="Agent system prompt",
                    description="Load this agent's system prompt into the conversation.",
                )
            ]
        )

    async def get_prompt(ctx: ServerRequestContext[Any], params: types.GetPromptRequestParams) -> types.GetPromptResult:
        request_context = context(ctx)
        name = params.name
        if name != AGENT_PROMPT_NAME or "get_prompt" not in visible_tool_names(request_context):
            raise ValueError(f"Unknown prompt: {name}")
        rendered = await TOOL_HANDLERS["get_prompt"](request_context, {})
        return types.GetPromptResult(
            description=f"System prompt for {request_context.agent.name}",
            messages=[
                types.PromptMessage(role="user", content=types.TextContent(type="text", text=rendered["system_prompt"]))
            ],
        )

    server = AgentMcpServer(
        "agentflow-agent",
        on_list_tools=list_tools,
        on_call_tool=call_tool,
        on_list_prompts=list_prompts,
        on_get_prompt=get_prompt,
    )

    async def discover(ctx: ServerRequestContext[Any], _params: types.RequestParams | None) -> types.DiscoverResult:
        request_context = context(ctx)
        return types.DiscoverResult(
            supported_versions=list(MODERN_PROTOCOL_VERSIONS),
            capabilities=server.get_capabilities(protocol_version=ctx.protocol_version),
            instructions=request_context.exposure.instructions or request_context.agent.description or None,
        )

    server.add_request_handler("server/discover", types.RequestParams, discover)
    return server


agent_mcp_server = build_agent_mcp_server()
agent_mcp_session_manager = StreamableHTTPSessionManager(app=agent_mcp_server, stateless=True)


@asynccontextmanager
async def agent_mcp_lifespan() -> AsyncIterator[None]:
    """Run the stateless session manager's task group for the life of the API process."""
    async with agent_mcp_session_manager.run():
        yield
