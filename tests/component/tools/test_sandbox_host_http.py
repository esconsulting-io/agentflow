"""Ordinary sandbox fetch crosses the host bridge with its persisted network permission."""

import base64
from unittest.mock import AsyncMock
from uuid import uuid4

from agentflow_core.models.executable import EventType
from agentflow_core.models.tool_data import ToolData
from agentflow_core.tenant_scope import current_tenant_id
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.tools.sandbox.worker_pool import shutdown_sandbox_worker_pool
from agentflow_core.tools.tool_service import tool_runtime_from_data


async def test_sandbox_fetch_uses_host_transport_and_preserves_json(monkeypatch):
    transport = AsyncMock(
        return_value={
            "status": 200,
            "headers": {"content-type": "application/json"},
            "body_base64": base64.b64encode(b'{"items":[1,2,3]}').decode(),
        }
    )
    monkeypatch.setattr("agentflow_core.tools.sandbox.http_requests.sandbox_http_request", transport)
    tool = tool_runtime_from_data(
        ToolData(
            is_public=True,
            id=str(uuid4()),
            name="public_fetch",
            description="Read a declared public endpoint.",
            source="toolkit",
            function_code=(
                "export async function public_fetch() { "
                'return await (await fetch("https://api.example.com/data")).json(); }'
            ),
            configuration={
                "secure_execution": True,
                "sandbox_mode": "sugarbun",
                "export_name": "public_fetch",
                "network_allowlist": ["api.example.com"],
                "param_names": [],
                "args_schema": {"type": "object", "properties": {}},
            },
        )
    )
    token = current_tenant_id.set("tenant-public-fetch")
    try:
        runtime = build_tool_runtime_context(call_id=str(uuid4()), tenant_id="tenant-public-fetch")
        events = [event async for event in tool.run(input={}, runtime=runtime)]
        assert [event.content for event in events if event.type == EventType.ERROR] == []
        assert events[-1].content["result"] == {"items": [1, 2, 3]}
        transport.assert_awaited_once_with(
            "https://api.example.com/data", method="GET", headers={}, body=None, allowed_hosts=("api.example.com",)
        )
    finally:
        current_tenant_id.reset(token)
        await shutdown_sandbox_worker_pool()
