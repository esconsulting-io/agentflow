"""Exercise scoped integration authorization through real SugarBun worker host calls."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from agentflow_core.connections.workspace_keys import WorkspaceApiKey
from agentflow_core.context.tool_context import get_auth_principal, set_auth_principal
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.models.executable import EventType
from agentflow_core.models.tool_data import ToolData
from agentflow_core.tenant_scope import current_tenant_id
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.tools.sandbox.sugarbun_pool import shutdown_sugarbun_worker_pool
from agentflow_core.tools.tool_service import tool_runtime_from_data
from agentflow_core.utils.principal_ref import PrincipalRef


def _workspace_key(fields: dict[str, str]) -> WorkspaceApiKey:
    """The key a workspace connection resolves to, as the store returns it."""
    return WorkspaceApiKey(
        provider_id="test_provider",
        connection_id="00000000-0000-4000-8000-000000000001",
        source="tenant",
        fields=fields,
    )


@pytest.mark.parametrize("use_slug", [True, False])
@pytest.mark.parametrize("auth_type", ["none", "api_key"])
async def test_secure_tool_keeps_selected_integration_scope_in_worker(monkeypatch, use_slug, auth_type):
    # Source/cutover admission has separate real PostgreSQL coverage; retain this worker scope regression.
    @asynccontextmanager
    async def admitted(*args, **kwargs):
        yield

    monkeypatch.setattr("agentflow_core.tools.sandbox.host_bridge.raw_credential_admission", admitted)
    monkeypatch.setattr("agentflow_core.tools.sandbox.credential_policy.record_successful_workflow", AsyncMock())
    integration_id = str(uuid4())
    reference = "qa_custom_api" if use_slug else integration_id
    tenant_id = f"qa-sandbox-{uuid4()}"
    definition = SimpleNamespace(
        id=integration_id,
        is_active=True,
        base_url="https://api.example.com",
        auth_type=auth_type,
        auth_header_name="X-API-Key" if auth_type == "api_key" else None,
        auth_query_param=None,
    )
    service = SimpleNamespace(get_runtime_definition=AsyncMock(return_value=definition))
    keys = AsyncMock(return_value=_workspace_key({"api_key": "synthetic-test-key"}))
    monkeypatch.setattr("agentflow_core.integrations.custom_api_catalog.get_custom_api_catalog", lambda: service)
    monkeypatch.setattr("agentflow_core.integrations.custom_api_connection.resolve_tenant_workspace_api_key", keys)
    source = f"""
import {{ integration }} from '@agentflow/sandbox';
export async function scoped_read() {{
  try {{
    const connection = await integration.credential('{reference}');
    return {{ available: true, base_url: connection.base_url }};
  }} catch (error) {{
    return {{ available: false, error: error.message }};
  }}
}}
"""
    tool = tool_runtime_from_data(
        ToolData(
            is_public=True,
            id=str(uuid4()),
            name="scoped_read",
            description="Resolve a synthetic saved integration without sending HTTP.",
            function_code=source,
            source="toolkit",
            configuration={
                "secure_execution": True,
                "sandbox_mode": "sugarbun",
                "export_name": "scoped_read",
                "param_names": [],
                "args_schema": {"type": "object", "properties": {}},
                "integration_dependencies": [{"integration_id": reference, "mode": "required"}],
            },
        )
    )
    previous_principal = get_auth_principal()
    tenant_token = current_tenant_id.set(tenant_id)
    try:
        # Reuse the same tool and warm worker across sibling scopes.
        for scope_type, enabled in [("hq", False), ("account", True), ("account", False)]:
            scope_id = str(uuid4())
            principal = AuthenticatedPrincipal(
                identity=PrincipalRef(
                    provider="test", issuer="https://qa.example.com", subject=str(uuid4()), kind="human"
                ),
                tenant_name=tenant_id,
                token_use=None,
                runtime_provider="external",
                runtime_scope_path=({"scopeType": scope_type, "scopeId": scope_id},),
                runtime_context={
                    "effectiveConfigDetail": {
                        "resourceDecisions": [
                            {
                                "version": "v1",
                                "registered": True,
                                "resource_type": "integration",
                                "resource_id": integration_id,
                                "strategy": "enablement",
                                "binding_action": "add" if enabled else "remove",
                                "enabled": enabled,
                                "scope_type": scope_type,
                                "scope_id": scope_id,
                            }
                        ]
                    }
                },
            )
            set_auth_principal(principal)
            runtime = build_tool_runtime_context(call_id=str(uuid4()), tenant_id=tenant_id)
            events = [event async for event in tool.run(input={}, runtime=runtime, stream=False)]
            errors = [event.content for event in events if event.type == EventType.ERROR]
            assert not errors, errors
            result = events[-1].content["result"]
            if enabled:
                assert result == {"available": True, "base_url": definition.base_url}
            else:
                assert result == {
                    "available": False,
                    "error": (
                        "ToolError(Tool: scoped_read): Custom API integration is not available in this execution scope."
                    ),
                }
            assert keys.await_count == (1 if auth_type == "api_key" and scope_type == "account" else 0)
    finally:
        set_auth_principal(previous_principal)
        current_tenant_id.reset(tenant_token)
        await shutdown_sugarbun_worker_pool()
