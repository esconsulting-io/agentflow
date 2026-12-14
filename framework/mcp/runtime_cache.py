"""Per-request key shared by MCP runtime and assignment checks."""

from __future__ import annotations

from framework.tools.runtime_context import ToolRuntimeContext


def mcp_runtime_cache_key(runtime: ToolRuntimeContext, server_id: str):
    return (
        runtime.identity.tenant_id,
        runtime.identity.user_id,
        runtime.identity.agent_id,
        runtime.execution.root_call_id or runtime.execution.call_id,
        server_id,
    )
