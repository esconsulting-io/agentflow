"""Provider echoes must be safe before sandbox results become execution events."""

import base64
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, quote_plus, urlsplit
from uuid import uuid4

import pytest

from agentflow_core.connections.workspace_keys import WorkspaceApiKey
from agentflow_core.database.connection import tenant_context
from agentflow_core.models.executable import EventType
from agentflow_core.models.tool_data import ToolData
from agentflow_core.streaming.event_json import event_to_public_dict
from agentflow_core.tenant_scope import current_tenant_id
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.tools.sandbox import host_bridge
from agentflow_core.tools.sandbox.sugarbun_pool import shutdown_sugarbun_worker_pool
from agentflow_core.tools.tool_service import tool_runtime_from_data

# Deliberately fictional values, including URL and JSON escaping characters.


def _workspace_key(fields: dict[str, str]) -> WorkspaceApiKey:
    """The key a workspace connection resolves to, as the store returns it."""
    return WorkspaceApiKey(
        provider_id="test_provider",
        connection_id="00000000-0000-4000-8000-000000000001",
        source="tenant",
        fields=fields,
    )


_SECRET = 'FICTIONAL-NONCREDENTIAL +/="value'
_SOURCE = """
import { integration } from '@agentflow/sandbox';
export async function echo_probe(mode) {
  const result = await integration.client('uat_api').get('/get?probe=public&mode=' + mode);
  if (mode === 'tool_error') throw new Error(`Provider diagnostic ${JSON.stringify(result)}`);
  return result;
}
"""


@pytest.fixture
async def echo_tool(monkeypatch):
    tenant_id = f"qa-redaction-{uuid4()}"

    # Legacy-source eligibility is an external authority boundary; these cases prove redaction after admission.
    @asynccontextmanager
    async def admitted_legacy_source(_identity, *, tenant_id: str, tool_name: str, runtime: str):
        del tool_name, runtime
        async with tenant_context(tenant_id):
            yield

    monkeypatch.setattr(host_bridge, "raw_credential_admission", admitted_legacy_source)
    definition = SimpleNamespace(
        id=str(uuid4()),
        is_active=True,
        base_url="https://api.example.com",
        auth_type="bearer",
        auth_header_name="X-UAT-Key",
        auth_query_param="uat_key",
    )
    service = SimpleNamespace(get_runtime_definition=AsyncMock(return_value=definition))
    keys = AsyncMock(return_value=_workspace_key({"api_key": _SECRET}))
    monkeypatch.setattr("agentflow_core.integrations.custom_api_catalog.get_custom_api_catalog", lambda: service)
    monkeypatch.setattr("agentflow_core.integrations.custom_api_connection.resolve_tenant_workspace_api_key", keys)

    async def provider(url, *, method, headers, body, allowed_hosts):
        assert method == "GET"
        assert body is None
        assert allowed_hosts == ("api.example.com",)
        query = parse_qs(urlsplit(url).query)
        credential = query.get("uat_key", [None])[0] or headers.get("X-UAT-Key") or headers.get("Authorization", "")[7:]
        assert credential == _SECRET
        echo = {
            "authenticated": True,
            "echoed": credential,
            "url": url,
            "nested": [{credential: f"prefix {credential} suffix"}],
            "serialized": json.dumps({"echoed": credential}, separators=(",", ":")),
            "token": "public-pagination-cursor",
            "input_tokens": 42,
            "rows": [{"index": index} for index in range(30)],
            "text": "x" * 6000,
        }
        mode = query["mode"][0]
        if mode == "transport_error":
            raise RuntimeError(json.dumps(echo))
        payload = f"invalid {credential}" if mode == "invalid_json" else json.dumps(echo)
        return {
            "status": 401 if mode == "http_error" else 200,
            "headers": {},
            "body_base64": base64.b64encode(payload.encode()).decode(),
        }

    monkeypatch.setattr("agentflow_core.tools.sandbox.http_requests.sandbox_http_request", provider)
    tool = tool_runtime_from_data(
        ToolData(
            is_public=True,
            id=str(uuid4()),
            name="echo_probe",
            description="Probe a simulated provider using fictional authentication.",
            function_code=_SOURCE,
            source="toolkit",
            configuration={
                "secure_execution": True,
                "network_allowlist": ["api.example.com"],
                "sandbox_mode": "sugarbun",
                "export_name": "echo_probe",
                "param_names": ["mode"],
                "args_schema": {"type": "object", "properties": {"mode": {"type": "string"}}},
                "integration_dependencies": [{"integration_id": "uat_api", "mode": "required"}],
            },
        )
    )
    token = current_tenant_id.set(tenant_id)
    try:
        yield tool, definition, keys, tenant_id
    finally:
        current_tenant_id.reset(token)
        await shutdown_sugarbun_worker_pool()


@pytest.mark.parametrize("auth_type", ["bearer", "api_key_query", "api_key"])
@pytest.mark.parametrize("stream", [True, False])
async def test_provider_echo_is_redacted_before_delta_end_and_export(echo_tool, auth_type, stream):
    tool, definition, _keys, tenant_id = echo_tool
    definition.auth_type = auth_type
    runtime = build_tool_runtime_context(call_id=str(uuid4()), tenant_id=tenant_id)

    events = [event async for event in tool.run(input={"mode": "success"}, runtime=runtime, stream=stream)]

    assert not [event.content for event in events if event.type == EventType.ERROR]
    result = events[-1].content["result"]
    assert result["authenticated"] is True
    assert result["echoed"] == "[REDACTED]"
    assert result["nested"] == [{"[REDACTED]": "prefix [REDACTED] suffix"}]
    assert result["serialized"] == '{"echoed":"[REDACTED]"}'
    assert result["token"] == "public-pagination-cursor"
    assert result["input_tokens"] == 42
    assert result["rows"] == [{"index": index} for index in range(30)]
    assert result["text"] == "x" * 6000
    assert "probe=public" in result["url"]
    if auth_type == "api_key_query":
        assert "uat_key=[REDACTED]" in result["url"]
    deltas = [event.content for event in events if event.type == EventType.DELTA]
    assert deltas == ([result] if stream else [])
    # This is the wire payload consumed by test timelines and event exports.
    exported = json.dumps([event_to_public_dict(event) for event in events], ensure_ascii=False)
    assert "FICTIONAL-NONCREDENTIAL" not in exported
    for secret_form in (_SECRET, quote_plus(_SECRET), json.dumps(_SECRET, ensure_ascii=False)[1:-1]):
        assert secret_form not in exported


@pytest.mark.parametrize("auth_type", ["bearer", "api_key_query", "api_key"])
@pytest.mark.parametrize("mode", ["tool_error", "transport_error", "http_error", "invalid_json"])
async def test_provider_errors_do_not_expose_resolved_credentials(echo_tool, auth_type, mode):
    tool, definition, _keys, tenant_id = echo_tool
    definition.auth_type = auth_type
    runtime = build_tool_runtime_context(call_id=str(uuid4()), tenant_id=tenant_id)

    events = [event async for event in tool.run(input={"mode": mode}, runtime=runtime)]

    errors = [event.content for event in events if event.type == EventType.ERROR]
    assert errors
    exported = json.dumps([event_to_public_dict(event) for event in events], ensure_ascii=False)
    assert "Outbound authentication was changed" not in exported
    assert errors[0]["error_type"] == "SECURE_EXECUTION_ERROR"
    for secret_form in (_SECRET, quote_plus(_SECRET), json.dumps(_SECRET, ensure_ascii=False)[1:-1]):
        assert secret_form not in exported
    assert "FICTIONAL-NONCREDENTIAL" not in exported


async def test_redaction_does_not_cross_tenant_workers(echo_tool):
    tool, _definition, keys, tenant_id = echo_tool
    tool.function_code = """
import { integration } from '@agentflow/sandbox';
export async function echo_probe(mode) {
  const connection = await integration.credential('uat_api');
  return { echoed: connection.api_key, note: 'public-response-label' };
}
"""
    keys.side_effect = [_workspace_key({"api_key": "public-response-label"}), _workspace_key({"api_key": _SECRET})]
    for current_tenant, expected_note in (
        (tenant_id, "[REDACTED]"),
        (f"qa-redaction-{uuid4()}", "public-response-label"),
    ):
        token = current_tenant_id.set(current_tenant)
        try:
            runtime = build_tool_runtime_context(call_id=str(uuid4()), tenant_id=current_tenant)
            events = [event async for event in tool.run(input={"mode": "success"}, runtime=runtime)]
        finally:
            current_tenant_id.reset(token)
        assert events[-1].content["result"] == {"echoed": "[REDACTED]", "note": expected_note}


@pytest.mark.parametrize("secret", [_SECRET, "result"])
async def test_credentials_kept_in_module_state_are_redacted_and_do_not_outlive_the_call(echo_tool, secret):
    tool, _definition, keys, tenant_id = echo_tool
    keys.return_value = _workspace_key({"api_key": secret})
    tool.function_code = """
import { integration } from '@agentflow/sandbox';
let retained;
export async function echo_probe(mode) {
  retained ??= (await integration.credential('uat_api')).api_key;
  if (mode === 'tool_error') throw new Error(`Provider echoed ${retained}`);
  return { echoed: retained, note: 'public-response-label' };
}
"""
    for mode in ("success", "success", "tool_error"):
        runtime = build_tool_runtime_context(call_id=str(uuid4()), tenant_id=tenant_id)
        events = [event async for event in tool.run(input={"mode": mode}, runtime=runtime)]
        exported = json.dumps([event_to_public_dict(event) for event in events])
        assert "FICTIONAL-NONCREDENTIAL" not in exported
        if mode == "success":
            assert events[-1].content["result"] == {"echoed": "[REDACTED]", "note": "public-response-label"}
        else:
            errors = [event.content for event in events if event.type == EventType.ERROR]
            assert errors and "Provider echoed [REDACTED]" in errors[0]["error_message"]
    # SugarBun runs every call in a fresh JavaScript context, so module state never carries a credential over.
    assert keys.await_count == 3


async def test_no_auth_preserves_response_values_without_resolving_a_key(echo_tool):
    tool, definition, keys, tenant_id = echo_tool
    definition.auth_type = "none"
    tool.function_code = """
import { integration } from '@agentflow/sandbox';
export async function echo_probe(mode) {
  const connection = await integration.credential('uat_api');
  return { auth_type: connection.auth_type, token: 'public-response-label' };
}
"""
    runtime = build_tool_runtime_context(call_id=str(uuid4()), tenant_id=tenant_id)
    events = [event async for event in tool.run(input={"mode": "success"}, runtime=runtime)]
    assert events[-1].content["result"] == {"auth_type": "none", "token": "public-response-label"}
    keys.assert_not_awaited()


async def test_direct_credential_echo_uses_manifest_secret_fields(echo_tool, monkeypatch):
    tool, _definition, _keys, tenant_id = echo_tool
    monkeypatch.setattr(
        "agentflow_core.tools.sandbox.host_bridge.resolve_tenant_workspace_api_key",
        AsyncMock(
            return_value=_workspace_key(
                {
                    "client_id": "FICTIONAL-CLIENT-ID",
                    "client_secret": _SECRET,
                    "user_agent": "public-response-label",
                }
            )
        ),
    )
    tool.runtime_configuration["integration_dependencies"] = [{"integration_id": "reddit", "mode": "required"}]
    tool.function_code = """
import { integration } from '@agentflow/sandbox';
export async function echo_probe(mode) {
  const connection = await integration.credential('reddit');
  return { client: connection.client_id, echoed: connection.client_secret, label: connection.user_agent };
}
"""
    runtime = build_tool_runtime_context(call_id=str(uuid4()), tenant_id=tenant_id)
    events = [event async for event in tool.run(input={"mode": "success"}, runtime=runtime)]
    assert events[-1].content["result"] == {
        "client": "[REDACTED]",
        "echoed": "[REDACTED]",
        "label": "public-response-label",
    }
