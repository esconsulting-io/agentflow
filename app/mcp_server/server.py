"""MCP protocol server shared by every exposed agent.

One low-level ``Server`` handles all agents: each request carries its :class:`AgentMcpRequestContext` (stashed on
the ASGI scope by the route), so the tool list, server name, and instructions are per agent. The transport runs
in stateless Streamable HTTP mode, so no session affinity is needed across API replicas.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import time
from typing import Any

from mcp import types
from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.models import InitializationOptions
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

from app.mcp_server.context import (
    AgentMcpRequestContext,
    bind_agent_mcp_runtime,
    current_agent_mcp_context,
    resolve_agent_mcp_context,
)
from app.mcp_server.tools import TOOL_HANDLERS, AgentMcpToolError, tool_definition, visible_tool_names
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text

logger = get_logger()

AGENT_PROMPT_NAME = "agent-system-prompt"


class AgentMcpServer(Server[Any, Any]):
    """Low-level MCP server whose initialize response names the exposed agent."""

    def create_initialization_options(
        self,
        notification_options: NotificationOptions | None = None,
        experimental_capabilities: dict[str, dict[str, Any]] | None = None,
    ) -> InitializationOptions:
        options = super().create_initialization_options(notification_options, experimental_capabilities)
        context = current_agent_mcp_context()
        if context is None:
            return options
        instructions = context.exposure.instructions or (context.agent.description or None)
        return options.model_copy(update={"server_name": context.exposure.server_name, "instructions": instructions})


def _error_result(message: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=message)], isError=True)


def build_agent_mcp_server() -> AgentMcpServer:
    server = AgentMcpServer("agentflow-agent")

    def context() -> AgentMcpRequestContext:
        resolved = resolve_agent_mcp_context(server.request_context.request)
        bind_agent_mcp_runtime(resolved)
        return resolved

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return [tool_definition(name) for name in visible_tool_names(context())]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict[str, Any]) -> Any:
        request_context = context()
        if name not in visible_tool_names(request_context):
            return _error_result(f"Unknown tool: {name}")
        started = time.perf_counter()
        outcome = "ok"
        try:
            return await TOOL_HANDLERS[name](request_context, arguments)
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

    @server.list_prompts()
    async def list_prompts() -> list[types.Prompt]:
        if "get_prompt" not in visible_tool_names(context()):
            return []
        return [
            types.Prompt(
                name=AGENT_PROMPT_NAME,
                title="Agent system prompt",
                description="Load this agent's system prompt into the conversation.",
            )
        ]

    @server.get_prompt()
    async def get_prompt(name: str, _arguments: dict[str, str] | None) -> types.GetPromptResult:
        request_context = context()
        if name != AGENT_PROMPT_NAME or "get_prompt" not in visible_tool_names(request_context):
            raise ValueError(f"Unknown prompt: {name}")
        rendered = await TOOL_HANDLERS["get_prompt"](request_context, {})
        return types.GetPromptResult(
            description=f"System prompt for {request_context.agent.name}",
            messages=[
                types.PromptMessage(role="user", content=types.TextContent(type="text", text=rendered["system_prompt"]))
            ],
        )

    return server


agent_mcp_server = build_agent_mcp_server()
agent_mcp_session_manager = StreamableHTTPSessionManager(app=agent_mcp_server, stateless=True)


@asynccontextmanager
async def agent_mcp_lifespan() -> AsyncIterator[None]:
    """Run the stateless session manager's task group for the life of the API process."""
    async with agent_mcp_session_manager.run():
        yield
