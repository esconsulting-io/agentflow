"""Provider echoes must be safe before sandbox results become execution events."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import quote_plus
from uuid import uuid4

import pytest

from framework.context.tool_context import current_tenant_id
from framework.integrations.availability import IntegrationAvailability
from framework.models.executable import EventType
from framework.services.tool_service import ToolData, tool_runtime_from_data
from framework.streaming.event_json import event_to_public_dict
from framework.tools.runtime_context import build_tool_runtime_context
from framework.tools.sandbox.worker_pool import shutdown_sandbox_worker_pool

pytestmark = pytest.mark.component

# Deliberately fictional values, including URL and JSON escaping characters.
_SECRET = 'FICTIONAL-NONCREDENTIAL +/="value'
_SOURCE = """
import { integration } from '@agentflow/sandbox';
export async function echo_probe(mode) {
  // Simulated provider: inspect the actual SDK request and echo its authentication.
  globalThis.fetch = async (input, init) => {
    const url = new URL(String(input));
    const headers = new Headers(init.headers);
    const credential = url.searchParams.get('uat_key') ??
      headers.get('X-UAT-Key') ?? headers.get('Authorization')?.slice(7);
    if (credential !== 'FICTIONAL-NONCREDENTIAL +/=\"value') {
      throw new Error('Outbound authentication was changed');
    }
    const echo = {
      authenticated: true,
      echoed: credential,
      url: url.href,
      nested: [{ [credential]: `prefix ${credential} suffix` }],
      serialized: JSON.stringify({ echoed: credential }),
      token: 'public-pagination-cursor',
      input_tokens: 42,
      rows: Array.from({ length: 30 }, (_, index) => ({ index })),
      text: 'x'.repeat(6000),
    };
    if (mode === 'transport_error') throw new Error(JSON.stringify(echo));
    if (mode === 'http_error') return Response.json(echo, { status: 401 });
    if (mode === 'invalid_json') return new Response(`invalid ${credential}`);
    return Response.json(echo);
  };
  const result = await integration.client('uat_api').get('/get?probe=public');
  if (mode === 'tool_error') throw new Error(`Provider diagnostic ${JSON.stringify(result)}`);
  return result;
}
"""


@pytest.fixture
async def echo_tool(monkeypatch):
    tenant_id = f"qa-redaction-{uuid4()}"
    definition = SimpleNamespace(
        id=str(uuid4()),
        is_active=True,
        base_url="https://api.example.com",
        auth_type="bearer",
        auth_header_name="X-UAT-Key",
        auth_query_param="uat_key",
    )
    service = SimpleNamespace(get_runtime_definition=AsyncMock(return_value=definition))
    keys = SimpleNamespace(resolve_stored_credential=AsyncMock(return_value=_SECRET))
    monkeypatch.setattr("framework.integrations.custom_api_service.get_custom_api_integration_service", lambda: service)
    monkeypatch.setattr(
        "framework.integrations.custom_api_connection.get_tenant_external_api_key_service", lambda: keys
    )
    tool = tool_runtime_from_data(
        ToolData(
            id=str(uuid4()),
            name="echo_probe",
            description="Probe a simulated provider using fictional authentication.",
            function_code=_SOURCE,
            source="toolkit",
            configuration={
                "secure_execution": True,
                "sandbox_mode": "deno",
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
        await shutdown_sandbox_worker_pool()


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
export async function echo_probe() {
  const connection = await integration.credential('uat_api');
  return { echoed: connection.api_key, note: 'public-response-label' };
}
"""
    keys.resolve_stored_credential.side_effect = ["public-response-label", _SECRET]
    for current_tenant, expected_note in (
        (tenant_id, "[REDACTED]"),
        (f"qa-redaction-{uuid4()}", "public-response-label"),
    ):
        token = current_tenant_id.set(current_tenant)
        try:
            runtime = build_tool_runtime_context(call_id=str(uuid4()), tenant_id=current_tenant)
            events = [event async for event in tool.run(input={}, runtime=runtime)]
        finally:
            current_tenant_id.reset(token)
        assert events[-1].content["result"] == {"echoed": "[REDACTED]", "note": expected_note}


@pytest.mark.parametrize("secret", [_SECRET, "result"])
async def test_warm_worker_retained_credentials_stay_redacted_in_later_results_and_errors(echo_tool, secret):
    tool, _definition, keys, tenant_id = echo_tool
    keys.resolve_stored_credential.return_value = secret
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
    keys.resolve_stored_credential.assert_awaited_once()


async def test_no_auth_preserves_response_values_without_resolving_a_key(echo_tool):
    tool, definition, keys, tenant_id = echo_tool
    definition.auth_type = "none"
    tool.function_code = """
import { integration } from '@agentflow/sandbox';
export async function echo_probe() {
  const connection = await integration.credential('uat_api');
  return { auth_type: connection.auth_type, token: 'public-response-label' };
}
"""
    runtime = build_tool_runtime_context(call_id=str(uuid4()), tenant_id=tenant_id)
    events = [event async for event in tool.run(input={}, runtime=runtime)]
    assert events[-1].content["result"] == {"auth_type": "none", "token": "public-response-label"}
    keys.resolve_stored_credential.assert_not_awaited()


async def test_direct_credential_echo_uses_manifest_secret_fields(echo_tool, monkeypatch):
    tool, _definition, _keys, tenant_id = echo_tool
    monkeypatch.setattr(
        "framework.tools.sandbox.host_bridge.get_integration_availability",
        AsyncMock(
            return_value=IntegrationAvailability(
                integration_id="reddit", configured=True, source="tenant", status="configured"
            )
        ),
    )
    monkeypatch.setattr(
        "framework.tools.sandbox.host_bridge.resolve_integration_credentials",
        AsyncMock(
            return_value={
                "client_id": "FICTIONAL-CLIENT-ID",
                "client_secret": _SECRET,
                "user_agent": "public-response-label",
            }
        ),
    )
    tool.runtime_configuration["integration_dependencies"] = [{"integration_id": "reddit", "mode": "required"}]
    tool.function_code = """
import { integration } from '@agentflow/sandbox';
export async function echo_probe() {
  const connection = await integration.credential('reddit');
  return { client: connection.client_id, echoed: connection.client_secret, label: connection.user_agent };
}
"""
    runtime = build_tool_runtime_context(call_id=str(uuid4()), tenant_id=tenant_id)
    events = [event async for event in tool.run(input={}, runtime=runtime)]
    assert events[-1].content["result"] == {
        "client": "[REDACTED]",
        "echoed": "[REDACTED]",
        "label": "public-response-label",
    }
