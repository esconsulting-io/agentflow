from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any, cast
import uuid

import httpx
from pydantic import ValidationError
import pytest

from app.endpoints.shared import BaseAgentRequest, ToolCallRequest
from framework.context.tool_context import clear_context
from framework.exceptions import ToolExecutionError, ToolValidationError
from framework.execution.runtime_context import RuntimeContext
from framework.knowledge.sources.url_safety import UnsafeUrlError
from framework.mcp.client import (
    DiscoveredMcpTool,
    McpClientError,
    McpDiscoveryResult,
    StreamableHttpMcpClient,
    _client_error,
)
from framework.mcp.credentials import (
    McpCredentialRecord,
    encrypt_mcp_credential_payload,
    headers_for_credential,
    validate_mcp_credential_payload,
    validate_mcp_header_map,
)
from framework.mcp.models import (
    McpServerRecord,
    McpToolConfiguration,
    build_agentflow_tool_name,
    index_imported_mcp_tools,
    parse_mcp_tool_configuration,
    validate_mcp_icon,
    validate_streamable_http_endpoint,
)
from framework.mcp.runtime_tool import McpTool
from framework.mcp.service import (
    McpService,
    McpServiceError,
    _catalog_status_for_imported_tool,
    _server_update_invalidates_imported_tools,
)
from framework.models.approval_models import ApprovalStatus
from framework.models.executable import Event, EventMetadata, EventType
from framework.services.approval_manager import get_approval_manager
from framework.services.tool_service import (
    TOOL_INACTIVE_REASON_DELETED,
    TOOL_INACTIVE_REASON_GLOBAL_DISABLED,
    TOOL_INACTIVE_REASON_KEY,
    ToolData,
    ToolService,
    _validate_tool_runtime_contract,
    tool_runtime_from_data,
)
from framework.tools.runtime_context import build_tool_runtime_context
from framework.utils.encryption import get_encryption_service
from framework.utils.kwargs_utils import build_execution_kwargs
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = pytest.mark.unit


class _FakeMcpClient:
    def __init__(self, result: dict[str, Any]) -> None:
        self.result = result
        self.calls: list[dict[str, Any]] = []

    async def call_tool(
        self,
        endpoint_url: str,
        *,
        remote_tool_name: str,
        arguments: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "arguments": arguments,
                "endpoint_url": endpoint_url,
                "headers": {} if headers is None else headers,
                "remote_tool_name": remote_tool_name,
            }
        )
        return self.result


def _server(
    *,
    allowed_credential_scopes: tuple[str, ...] = ("tenant", "user"),
    last_catalog: dict[str, Any] | None = None,
) -> McpServerRecord:
    return McpServerRecord(
        id=str(uuid.uuid4()),
        name="retail_demo",
        display_name="Retail Demo",
        description=None,
        endpoint_url="https://mcpdemo.tools/mcp",
        status="active",
        allowed_credential_scopes=allowed_credential_scopes,
        default_credential_scope="tenant",
        last_catalog=last_catalog,
    )


def _config(**overrides: Any) -> McpToolConfiguration:
    payload = {
        "server_id": str(uuid.uuid4()),
        "remote_tool_name": "return_policy",
        "input_schema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
            "$schema": "http://json-schema.org/draft-07/schema#",
        },
        "output_schema": None,
        "tool_digest": "a" * 64,
        "credential_scope_policy": "tenant_required",
        "catalog_status": "active",
    }
    payload.update(overrides)
    return McpToolConfiguration(**payload)


def _stored_mcp_configuration(
    *,
    server_id: str,
    remote_tool_name: str,
    tool_digest: str = "a" * 64,
    catalog_status: str = "active",
) -> dict[str, Any]:
    return {
        "display_name": f"Display {remote_tool_name}",
        "execution_timeout": 42.5,
        "require_approval": False,
        "tags": ["catalog", remote_tool_name],
        "runtime_visibility": {"mode": "all"},
        "mcp": {
            "server_id": server_id,
            "remote_tool_name": remote_tool_name,
            "input_schema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            "output_schema": None,
            "tool_digest": tool_digest,
            "credential_scope_policy": "tenant_required",
            "catalog_status": catalog_status,
        },
    }


def _event_payload(event: Event) -> dict[str, Any]:
    metadata = event.metadata or EventMetadata()
    return {
        "content": event.content,
        "metadata": {
            "additional_data": metadata.additional_data,
            "content_type": metadata.content_type,
            "description": metadata.description,
            "display_name": metadata.display_name,
        },
        "type": event.type.value,
    }


def test_validate_streamable_http_endpoint_rejects_legacy_sse() -> None:
    with pytest.raises(ValueError, match="/sse"):
        validate_streamable_http_endpoint("https://example.com/sse")


def test_validate_streamable_http_endpoint_rejects_private_ip_literal() -> None:
    with pytest.raises(ValueError, match="endpoint_url host must be public"):
        validate_streamable_http_endpoint("https://127.0.0.1/mcp")


def test_validate_streamable_http_endpoint_allows_toolset_query() -> None:
    endpoint = "https://mcp.datadoghq.com/api/unstable/mcp-server/mcp?toolsets=apm,llmobs"

    assert validate_streamable_http_endpoint(endpoint) == endpoint


def test_validate_streamable_http_endpoint_rejects_query_credentials() -> None:
    for query_key in ("api_key", "application_key", "applicationKey", "application.key", "token", "key"):
        with pytest.raises(ValueError, match="query must not include credentials"):
            validate_streamable_http_endpoint(f"https://example.com/mcp?{query_key}=secret")


def test_validate_streamable_http_endpoint_rejects_fragment() -> None:
    with pytest.raises(ValueError, match="params or fragment"):
        validate_streamable_http_endpoint("https://example.com/mcp#tools")


def test_validate_mcp_icon_accepts_inline_and_https_url() -> None:
    assert validate_mcp_icon("DD") == "DD"
    assert validate_mcp_icon("https://example.com/datadog.svg") == "https://example.com/datadog.svg"
    assert validate_mcp_icon("") is None


def test_validate_mcp_icon_rejects_loose_values() -> None:
    with pytest.raises(ValueError, match="unpadded"):
        validate_mcp_icon(" DD")
    with pytest.raises(ValueError, match="https"):
        validate_mcp_icon("http://example.com/datadog.svg")
    with pytest.raises(ValueError, match="query must not include credentials"):
        validate_mcp_icon("https://example.com/datadog.svg?application_key=secret")
    with pytest.raises(ValueError, match="host must be public"):
        validate_mcp_icon("https://127.0.0.1/datadog.svg")
    with pytest.raises(ValueError, match="16 characters"):
        validate_mcp_icon("this-inline-icon-is-too-long")


@pytest.mark.asyncio
async def test_mcp_client_rechecks_endpoint_public_network_at_request_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _deny_private_resolution(_endpoint: str) -> str:
        raise UnsafeUrlError("URL host resolves to a non-public address")

    monkeypatch.setattr("framework.mcp.client.assert_url_fetch_allowed", _deny_private_resolution)

    client = StreamableHttpMcpClient(timeout_seconds=0.1, read_timeout_seconds=0.1)

    with pytest.raises(McpClientError, match="MCP endpoint is not allowed"):
        await client.discover("https://example.test/mcp")


def test_build_agentflow_tool_name_preserves_supported_hyphen_segments() -> None:
    assert (
        build_agentflow_tool_name(server_name="retail-demo", remote_tool_name="return-policy")
        == "mcp_retail-demo_return-policy"
    )


def test_mcp_tool_rejects_args_not_allowed_by_exact_input_schema() -> None:
    tool = McpTool(
        name="mcp_retail_demo_return_policy",
        description="Return policy",
        mcp_config=_config(),
        require_approval=False,
        client=_FakeMcpClient({"content": [], "structuredContent": None, "isError": False}),
    )

    with pytest.raises(ToolValidationError, match="Additional properties are not allowed"):
        tool._parse_and_validate_input({"unexpected": "nope"})


def test_mcp_tool_rejects_non_boolean_user_credential_flag() -> None:
    with pytest.raises(ValueError, match="mcp_use_user_credential must be a boolean"):
        build_tool_runtime_context(
            call_id="mcp_call_invalid",
            mcp_use_user_credential="false",  # type: ignore[arg-type]
        )


def test_mcp_user_credential_request_control_is_runtime_only() -> None:
    request = BaseAgentRequest(message="Use the tool", message_id="msg-1", mcp_use_user_credential=True)
    assert (
        build_execution_kwargs(request, include_llm_overrides=False, include_capabilities=False)[
            "mcp_use_user_credential"
        ]
        is True
    )
    assert "mcp_use_user_credential" not in build_execution_kwargs(
        BaseAgentRequest(message="Use the tool", message_id="msg-2"),
        include_llm_overrides=False,
        include_capabilities=False,
    )
    assert ToolCallRequest(arguments={}, mcp_use_user_credential=True).mcp_use_user_credential is True

    with pytest.raises(ValidationError):
        BaseAgentRequest(message="Use the tool", message_id="msg-3", mcp_use_user_credential="true")
    with pytest.raises(ValidationError):
        ToolCallRequest(arguments={}, mcp_use_user_credential="false")


@pytest.mark.asyncio
async def test_mcp_tool_runs_through_native_events_without_auth_leak(monkeypatch: pytest.MonkeyPatch) -> None:
    result = {
        "content": [
            {
                "type": "text",
                "text": "Items can be returned within 30 days in original condition.",
            }
        ],
        "structuredContent": None,
        "isError": False,
    }
    fake_client = _FakeMcpClient(result)
    server = _server(allowed_credential_scopes=("tenant",))
    persisted = ToolData(
        id=str(uuid.uuid4()),
        name="mcp_retail_demo_return_policy",
        description="This tool requires user approval before execution.",
        function_code=None,
        configuration={
            "mcp": _config(server_id=server.id).__dict__,
            "require_approval": False,
        },
        source="mcp_server",
    )
    tool = tool_runtime_from_data(persisted)
    assert isinstance(tool, McpTool)
    tool._mcp_client = fake_client

    async def _get_server(server_id: str, *, session=None):  # noqa: ANN001
        assert server_id == server.id
        return server

    async def _get_runtime_credential(*, server_id: str, credential_scope: str, user_id: str | None, session=None):  # noqa: ANN001
        assert server_id == server.id
        assert credential_scope == "tenant"
        assert user_id is None
        return McpCredentialRecord(
            id=str(uuid.uuid4()),
            server_id=server.id,
            credential_scope="tenant",
            user_id=None,
            auth_type="none",
            encrypted_payload=None,
            status="active",
        )

    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(McpService, "get_runtime_credential", _get_runtime_credential)

    async with asyncio.timeout(5):
        events = [
            event
            async for event in tool.run(
                input={},
                runtime=build_tool_runtime_context(call_id=str(uuid.uuid4())),
                stream=True,
                verbose=True,
            )
        ]

    assert [event.type for event in events] == [EventType.START, EventType.DELTA, EventType.END]
    assert events[-1].content["result"] == result
    assert fake_client.calls == [
        {
            "arguments": {},
            "endpoint_url": "https://mcpdemo.tools/mcp",
            "headers": {},
            "remote_tool_name": "return_policy",
        }
    ]
    serialized = json.dumps([_event_payload(event) for event in events], default=str).lower()
    for forbidden in ("authorization", "bearer", "credential", "access_token", "refresh_token", "secret"):
        assert forbidden not in serialized


@pytest.mark.asyncio
async def test_mcp_tool_uses_eval_fixture_before_credentials_or_remote_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture_result = {
        "content": [{"type": "text", "text": "Fixture return policy"}],
        "structuredContent": None,
        "isError": False,
    }
    fixture_calls: list[dict[str, Any]] = []

    async def _dispatch_fixture(**kwargs: Any) -> dict[str, Any]:
        fixture_calls.append(kwargs)
        return fixture_result

    monkeypatch.setattr("framework.evals.dispatcher.dispatch_fixture_tool", _dispatch_fixture)
    fake_client = _FakeMcpClient({"content": [], "structuredContent": None, "isError": False})
    tool = McpTool(
        name="mcp_retail_demo_return_policy",
        description="Return policy",
        mcp_config=_config(
            input_schema={
                "type": "object",
                "properties": {"limit": {"type": "integer", "default": 25}},
                "additionalProperties": False,
                "$schema": "http://json-schema.org/draft-07/schema#",
            }
        ),
        client=fake_client,
    )

    async def _unexpected_server_resolution() -> McpServerRecord:
        raise AssertionError("fixture-backed MCP tools must not resolve live servers")

    monkeypatch.setattr(tool, "_resolve_server", _unexpected_server_resolution)
    events = [
        event
        async for event in tool.run(
            input={},
            runtime=build_tool_runtime_context(
                call_id="mcp_fixture_call",
                conversation_id="fixture-conversation",
                request_context=RuntimeContext(eval_fixture_set="demo"),
            ),
            stream=True,
            verbose=True,
        )
    ]

    assert events[-1].type is EventType.END
    assert events[-1].content["result"] == fixture_result
    assert fixture_calls == [
        {
            "fixture_set": "demo",
            "conversation_id": "fixture-conversation",
            "tool_name": "mcp_retail_demo_return_policy",
            "arguments": {"limit": 25},
        }
    ]
    assert fake_client.calls == []


@pytest.mark.asyncio
async def test_mcp_tool_user_override_uses_user_credential_without_remote_arg_leak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    try:
        result = {
            "content": [{"type": "text", "text": "Personal account result"}],
            "structuredContent": None,
            "isError": False,
        }
        fake_client = _FakeMcpClient(result)
        server = _server(allowed_credential_scopes=("tenant", "user"))
        tool = McpTool(
            name="mcp_retail_demo_return_policy",
            description="Return policy",
            mcp_config=_config(
                server_id=server.id,
                credential_scope_policy="tenant_default_user_override",
            ),
            require_approval=False,
            client=fake_client,
        )

        async def _get_server(server_id: str, *, session=None):  # noqa: ANN001
            assert server_id == server.id
            return server

        async def _get_runtime_credential(  # noqa: ANN001
            *,
            server_id: str,
            credential_scope: str,
            user_id: str | None,
            session=None,
        ):
            assert server_id == server.id
            assert credential_scope == "user"
            assert user_id == "auth0|user"
            return McpCredentialRecord(
                id=str(uuid.uuid4()),
                server_id=server.id,
                credential_scope="user",
                user_id="auth0|user",
                auth_type="static_headers",
                encrypted_payload=encrypt_mcp_credential_payload(
                    {"headers": {"Authorization": "Bearer personal-token"}}
                ),
                status="active",
                background_safe=True,
                refreshable=True,
            )

        monkeypatch.setattr(McpService, "get_server", _get_server)
        monkeypatch.setattr(McpService, "get_runtime_credential", _get_runtime_credential)

        events = [
            event
            async for event in tool.run(
                input={},
                runtime=build_tool_runtime_context(
                    call_id="mcp_call_2",
                    user_id="auth0|user",
                    mcp_use_user_credential=True,
                ),
                stream=True,
                verbose=True,
            )
        ]

        assert events[-1].content["result"] == result
        assert fake_client.calls == [
            {
                "arguments": {},
                "endpoint_url": "https://mcpdemo.tools/mcp",
                "headers": {"Authorization": "Bearer personal-token"},
                "remote_tool_name": "return_policy",
            }
        ]
        serialized = json.dumps([_event_payload(event) for event in events], default=str).lower()
        assert "personal-token" not in serialized
    finally:
        get_encryption_service.cache_clear()


@pytest.mark.asyncio
async def test_create_mcp_tool_hydrates_default_approval_before_remote_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved_tools: list[ToolData] = []
    approver_id = canonical_test_user_id("mcp-admin")

    async def _save_tool(tool: ToolData, *, session=None) -> bool:  # noqa: ANN001
        assert session is None
        saved_tools.append(tool)
        return True

    monkeypatch.setattr(ToolService, "_save_tool", _save_tool)

    created = await ToolService.create_mcp_tool(
        user_id=approver_id,
        name="mcp_retail_demo_return_policy",
        description="No approval is required for this tool.",
        mcp_config={
            "server_id": str(uuid.uuid4()),
            "remote_tool_name": "return_policy",
            "input_schema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            "output_schema": None,
            "tool_digest": "b" * 64,
            "credential_scope_policy": "tenant_required",
            "catalog_status": "active",
        },
    )

    assert saved_tools == [created]
    assert created.function_code is None
    assert created.source == "mcp_server"
    assert created.is_active is False
    assert created.metadata[TOOL_INACTIVE_REASON_KEY] == TOOL_INACTIVE_REASON_GLOBAL_DISABLED
    assert created.configuration["require_approval"] is True
    runtime_tool = tool_runtime_from_data(created)
    assert isinstance(runtime_tool, McpTool)
    fake_client = _FakeMcpClient({"content": [], "structuredContent": None, "isError": False})
    runtime_tool._mcp_client = fake_client
    events = []
    clear_context()
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="tenant-a",
        user_id=approver_id,
    )
    try:
        async for event in runtime_tool.run(
            input={},
            runtime=build_tool_runtime_context(call_id=str(uuid.uuid4())),
            stream=True,
            verbose=False,
        ):
            events.append(event)
            if event.type is EventType.APPROVAL_REQUIRED:
                await get_approval_manager().respond_to_approval(
                    event.content["id"],
                    status=ApprovalStatus.DENIED,
                    approver_id=approver_id,
                    reason="Regression test denial",
                )
    finally:
        clear_context()

    assert EventType.APPROVAL_REQUIRED in [event.type for event in events]
    assert EventType.APPROVAL_DENIED in [event.type for event in events]
    assert fake_client.calls == []


@pytest.mark.asyncio
async def test_tool_service_create_mcp_tool_preserves_import_disabled_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved_tools: list[ToolData] = []

    async def _save_tool(tool: ToolData, *, session=None) -> bool:  # noqa: ANN001
        saved_tools.append(tool)
        return True

    monkeypatch.setattr(ToolService, "_save_tool", _save_tool)

    created = await ToolService.create_mcp_tool(
        user_id="auth0|admin",
        name="mcp_retail_demo_return_policy",
        description="Return policy",
        mcp_config={
            "server_id": str(uuid.uuid4()),
            "remote_tool_name": "return_policy",
            "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
            "output_schema": None,
            "tool_digest": "b" * 64,
            "credential_scope_policy": "tenant_required",
            "catalog_status": "active",
        },
        metadata={TOOL_INACTIVE_REASON_KEY: "deleted"},
    )

    assert saved_tools == [created]
    assert created.is_active is False
    assert created.metadata[TOOL_INACTIVE_REASON_KEY] == TOOL_INACTIVE_REASON_GLOBAL_DISABLED


def test_tool_service_mcp_hydration_rejects_non_boolean_require_approval() -> None:
    tool_data = ToolData(
        id=str(uuid.uuid4()),
        name="mcp_retail_demo_return_policy",
        description="Return policy",
        function_code=None,
        source="mcp_server",
        configuration={
            "require_approval": "false",
            "mcp": {
                "server_id": str(uuid.uuid4()),
                "remote_tool_name": "return_policy",
                "input_schema": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                "output_schema": None,
                "tool_digest": "b" * 64,
                "credential_scope_policy": "tenant_required",
                "catalog_status": "active",
            },
        },
    )

    with pytest.raises(ValueError, match="configuration.require_approval must be a boolean"):
        tool_runtime_from_data(tool_data)


def test_tool_service_mcp_contract_rejects_ignored_top_level_config() -> None:
    with pytest.raises(ValueError, match="Unsupported MCP tool configuration keys"):
        _validate_tool_runtime_contract(
            name="mcp_retail_demo_return_policy",
            description="Return policy",
            function_code=None,
            configuration={
                "mcp": _config().__dict__,
                "parameters": {},
                "require_approval": True,
            },
            source="mcp_server",
        )


def test_mcp_tool_rejects_invalid_execution_timeout() -> None:
    with pytest.raises(ValueError, match="execution_timeout must be a positive number"):
        McpTool(
            name="mcp_retail_demo_return_policy",
            description="Return policy",
            mcp_config=_config(),
            require_approval=False,
            execution_timeout=True,
            client=_FakeMcpClient({"content": [], "structuredContent": None, "isError": False}),
        )


def test_mcp_tool_configuration_rejects_non_uuid_server_id() -> None:
    with pytest.raises(ValueError, match="mcp.server_id must be a UUID string"):
        _config(server_id="not-a-uuid")


def test_imported_mcp_tool_index_round_trips_status_without_mutating_outer_configuration() -> None:
    server_id = str(uuid.uuid4())
    original = _stored_mcp_configuration(
        server_id=server_id,
        remote_tool_name="return_policy",
        catalog_status="active",
    )
    tool = SimpleNamespace(id=str(uuid.uuid4()), name="mcp_retail_demo_return_policy", configuration=original)

    indexed = index_imported_mcp_tools([tool])
    updated = indexed["return_policy"].configuration_with_catalog_status("needs_review")

    assert parse_mcp_tool_configuration(updated).catalog_status == "needs_review"
    assert original["mcp"]["catalog_status"] == "active"
    assert {key: value for key, value in updated.items() if key != "mcp"} == {
        key: value for key, value in original.items() if key != "mcp"
    }
    assert {key: value for key, value in updated["mcp"].items() if key != "catalog_status"} == {
        key: value for key, value in original["mcp"].items() if key != "catalog_status"
    }


@pytest.mark.parametrize(
    ("configuration", "message"),
    [
        ([], "Tool configuration must be an object"),
        ({"mcp": []}, "MCP tools require configuration.mcp"),
        (
            {"mcp": {"catalog_status": "active"}},
            "Missing configuration.mcp keys",
        ),
        (
            {
                "mcp": {
                    **_stored_mcp_configuration(
                        server_id="29dc6b79-916a-4c94-a9c4-334a34d8bb57",
                        remote_tool_name="return_policy",
                    )["mcp"],
                    "unknown": True,
                }
            },
            "Unsupported configuration.mcp keys",
        ),
    ],
)
def test_imported_mcp_tool_index_rejects_malformed_missing_and_extra_keys(
    configuration: Any,
    message: str,
) -> None:
    tool = SimpleNamespace(id="tool-bad", name="mcp_bad", configuration=configuration)

    with pytest.raises(ValueError, match=message):
        index_imported_mcp_tools([tool])


def test_mcp_tool_public_schema_strips_framework_params_and_injects_blocking() -> None:
    tool = McpTool(
        name="mcp_catalog_lookup",
        description="Lookup catalog",
        auth="service",
        supports_async=True,
        mcp_config=_config(
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "conversation_history": {"type": "string"},
                    "credentials": {"type": "object"},
                },
                "required": ["query", "conversation_history"],
                "additionalProperties": False,
            }
        ),
        client=_FakeMcpClient({"content": [], "structuredContent": None, "isError": False}),
    )

    schema = tool.input_schema_openai

    assert set(schema["properties"]) == {"query", "blocking"}
    assert schema["required"] == ["query"]
    assert tool._parse_and_validate_input(
        {"query": "return policy", "conversation_history": "hidden", "credentials": {}, "blocking": False}
    ) == {"query": "return policy"}


def test_mcp_user_credential_requires_background_safe_for_async(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    try:
        credential = McpCredentialRecord(
            id=str(uuid.uuid4()),
            server_id=str(uuid.uuid4()),
            credential_scope="user",
            user_id="auth0|user",
            auth_type="static_headers",
            encrypted_payload=encrypt_mcp_credential_payload({"headers": {"Authorization": "Bearer secret"}}),
            status="active",
            background_safe=False,
            refreshable=True,
        )

        with pytest.raises(ValueError, match="background-safe"):
            headers_for_credential(
                credential,
                credential_scope="user",
                supports_async=True,
            )
    finally:
        get_encryption_service.cache_clear()


def test_mcp_user_credential_rejects_padded_user_id() -> None:
    with pytest.raises(ValueError, match="non-empty unpadded user_id"):
        McpCredentialRecord(
            id=str(uuid.uuid4()),
            server_id=str(uuid.uuid4()),
            credential_scope="user",
            user_id=" auth0|user ",
            auth_type="none",
            encrypted_payload=None,
            status="active",
        )


def test_mcp_none_credential_rejects_disabled_status() -> None:
    credential = McpCredentialRecord(
        id=str(uuid.uuid4()),
        server_id=str(uuid.uuid4()),
        credential_scope="tenant",
        user_id=None,
        auth_type="none",
        encrypted_payload=None,
        status="disabled",
    )

    with pytest.raises(ValueError, match="MCP credential is not active: disabled"):
        headers_for_credential(
            credential,
            credential_scope="tenant",
            supports_async=False,
        )


def test_mcp_credential_record_rejects_retired_status_vocabulary() -> None:
    with pytest.raises(ValueError, match="Invalid MCP credential status"):
        McpCredentialRecord(
            id=str(uuid.uuid4()),
            server_id=str(uuid.uuid4()),
            credential_scope="tenant",
            user_id=None,
            auth_type="none",
            encrypted_payload=None,
            status="expired",  # type: ignore[arg-type]
        )


def test_mcp_credential_record_rejects_none_strategy_payload() -> None:
    with pytest.raises(ValueError, match="none must not include payload"):
        McpCredentialRecord(
            id=str(uuid.uuid4()),
            server_id=str(uuid.uuid4()),
            credential_scope="tenant",
            user_id=None,
            auth_type="none",
            encrypted_payload={"__type": "agentflow.encrypted_mcp_credentials.v1", "ciphertext": "not-decrypted"},
            status="active",
        )


def test_mcp_credential_record_rejects_non_boolean_background_flags() -> None:
    with pytest.raises(ValueError, match="background_safe must be a boolean"):
        McpCredentialRecord(
            id=str(uuid.uuid4()),
            server_id=str(uuid.uuid4()),
            credential_scope="tenant",
            user_id=None,
            auth_type="none",
            encrypted_payload=None,
            status="active",
            background_safe="true",  # type: ignore[arg-type]
        )


def test_mcp_none_credential_rejects_payload() -> None:
    with pytest.raises(ValueError, match="none must not include payload"):
        validate_mcp_credential_payload(
            auth_type="none",
            payload={"headers": {"Authorization": "Bearer secret"}},
        )


def test_mcp_static_headers_reject_control_characters_and_case_duplicate_names() -> None:
    with pytest.raises(ValueError, match="control characters"):
        validate_mcp_credential_payload(
            auth_type="static_headers",
            payload={"headers": {"Authorization": "Bearer token\nInjected: x"}},
        )
    with pytest.raises(ValueError, match="names must be unique"):
        validate_mcp_credential_payload(
            auth_type="static_headers",
            payload={"headers": {"Authorization": "Bearer one", "authorization": "Bearer two"}},
        )


def test_mcp_static_headers_accepts_datadog_api_and_application_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    try:
        credential = McpCredentialRecord(
            id=str(uuid.uuid4()),
            server_id=str(uuid.uuid4()),
            credential_scope="tenant",
            user_id=None,
            auth_type="static_headers",
            encrypted_payload=encrypt_mcp_credential_payload(
                {
                    "headers": {
                        "DD_API_KEY": "test-api-key",
                        "DD_APPLICATION_KEY": "test-application-key",
                    }
                }
            ),
            status="active",
        )

        assert headers_for_credential(credential, credential_scope="tenant", supports_async=False) == {
            "DD_API_KEY": "test-api-key",
            "DD_APPLICATION_KEY": "test-application-key",
        }
    finally:
        get_encryption_service.cache_clear()


def test_mcp_runtime_headers_reject_case_insensitive_tenant_header_collision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    try:
        credential = McpCredentialRecord(
            id=str(uuid.uuid4()),
            server_id=str(uuid.uuid4()),
            credential_scope="tenant",
            user_id=None,
            auth_type="static_headers",
            encrypted_payload=encrypt_mcp_credential_payload({"headers": {"X-Tenant-ID": "tenant-from-credential"}}),
            status="active",
        )

        with pytest.raises(ValueError, match="tenant_context_header must not collide"):
            headers_for_credential(
                credential,
                credential_scope="tenant",
                supports_async=False,
                tenant_id="agentflow",
                tenant_context_header="x-tenant-id",
            )
    finally:
        get_encryption_service.cache_clear()


def test_validate_mcp_header_map_rejects_raw_sdk_header_controls() -> None:
    with pytest.raises(ValueError, match="control characters"):
        validate_mcp_header_map({"Authorization": "Bearer token\r\nInjected: x"})


def test_mcp_client_error_unwraps_task_group_http_status() -> None:
    request = httpx.Request("POST", "https://mcp.datadoghq.com/api/unstable/mcp-server/mcp")
    response = httpx.Response(401, request=request)
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        grouped_error = ExceptionGroup("unhandled errors in a TaskGroup", [exc])
    else:
        raise AssertionError("Expected HTTPX to raise for 401")
    error = _client_error(
        "MCP discovery failed for https://mcp.datadoghq.com/api/unstable/mcp-server/mcp", grouped_error
    )

    assert "HTTP 401 Unauthorized" in str(error)
    assert "MCP server rejected the configured credentials" in str(error)
    assert "TaskGroup" not in str(error)


def _oauth_payload(**overrides: Any) -> dict[str, Any]:
    tokens = {
        "access_token": "access-token-value",
        "refresh_token": "refresh-token-value",
        "expires_at": "2026-06-12T00:00:00+00:00",
        "scope": "read write",
        "token_type": "Bearer",
    }
    tokens.update(overrides.pop("tokens", {}))
    payload: dict[str, Any] = {
        "tokens": tokens,
        "client_info": {"redirect_uris": ["https://client.test/callback"], "client_id": "client-id"},
        "authorization_server": "https://auth.test/",
        "resource": "https://mcpdemo.tools/mcp",
    }
    payload.update(overrides)
    return payload


def test_mcp_rejects_unimplemented_auth_types() -> None:
    # "oauth" with a valid payload now validates.
    validate_mcp_credential_payload(auth_type="oauth", payload=_oauth_payload())

    # "syncly_auth_service" and other auth types still reject at the contract boundary.
    with pytest.raises(ValueError, match="Unsupported MCP auth type"):
        validate_mcp_credential_payload(
            auth_type="syncly_auth_service",
            payload={"headers": {"Authorization": "Bearer secret"}},
        )


def test_mcp_oauth_payload_rejects_malformed_shapes() -> None:
    with pytest.raises(ValueError, match="tokens is missing required keys"):
        validate_mcp_credential_payload(
            auth_type="oauth",
            payload=_oauth_payload(tokens={"access_token": None}) | {"tokens": {"token_type": "Bearer"}},
        )
    with pytest.raises(ValueError, match="access_token must be a non-empty string"):
        validate_mcp_credential_payload(
            auth_type="oauth",
            payload={"tokens": {"access_token": "", "token_type": "Bearer"}},
        )
    with pytest.raises(ValueError, match="has unsupported keys"):
        validate_mcp_credential_payload(
            auth_type="oauth",
            payload=_oauth_payload() | {"surprise": "value"},
        )
    with pytest.raises(ValueError, match="expires_at must be an ISO-8601"):
        validate_mcp_credential_payload(
            auth_type="oauth",
            payload={"tokens": {"access_token": "a", "token_type": "Bearer", "expires_at": "not-a-date"}},
        )
    with pytest.raises(ValueError, match="token_type must be exactly 'Bearer'"):
        validate_mcp_credential_payload(
            auth_type="oauth",
            payload={"tokens": {"access_token": "a", "token_type": "bearer"}},
        )
    with pytest.raises(ValueError, match="tokens.expires_at must include a UTC timezone offset"):
        validate_mcp_credential_payload(
            auth_type="oauth",
            payload={"tokens": {"access_token": "a", "token_type": "Bearer", "expires_at": "2026-06-12T00:00:00"}},
        )


def test_mcp_oauth_headers_emit_bearer_and_block_needs_reauth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    try:
        encrypted = encrypt_mcp_credential_payload(_oauth_payload())
        active = McpCredentialRecord(
            id=str(uuid.uuid4()),
            server_id=str(uuid.uuid4()),
            credential_scope="tenant",
            user_id=None,
            auth_type="oauth",
            encrypted_payload=encrypted,
            status="active",
        )
        assert headers_for_credential(active, credential_scope="tenant", supports_async=False) == {
            "Authorization": "Bearer access-token-value"
        }

        needs_reauth = McpCredentialRecord(
            id=str(uuid.uuid4()),
            server_id=str(uuid.uuid4()),
            credential_scope="tenant",
            user_id=None,
            auth_type="oauth",
            encrypted_payload=encrypted,
            status="needs_reauth",
        )
        with pytest.raises(ValueError, match="MCP credential is not active: needs_reauth"):
            headers_for_credential(needs_reauth, credential_scope="tenant", supports_async=False)
    finally:
        get_encryption_service.cache_clear()


def test_mcp_catalog_status_tracks_digest_without_rewriting_contract() -> None:
    assert (
        _catalog_status_for_imported_tool(
            latest_tool_digests={"return_policy": "b" * 64},
            remote_tool_name="return_policy",
            imported_tool_digest="a" * 64,
        )
        == "needs_review"
    )
    assert (
        _catalog_status_for_imported_tool(
            latest_tool_digests={},
            remote_tool_name="return_policy",
            imported_tool_digest="a" * 64,
        )
        == "unavailable"
    )


def test_mcp_server_scope_changes_invalidate_imported_tools() -> None:
    current = _server(allowed_credential_scopes=("tenant", "user"))
    updated = McpServerRecord(
        id=current.id,
        name=current.name,
        display_name=current.display_name,
        description=current.description,
        endpoint_url=current.endpoint_url,
        status=current.status,
        allowed_credential_scopes=("tenant",),
        default_credential_scope="tenant",
        tenant_context_header=current.tenant_context_header,
        last_catalog=current.last_catalog,
        catalog_digest=current.catalog_digest,
        last_discovered_at=current.last_discovered_at,
    )

    assert _server_update_invalidates_imported_tools(current, updated) is True


@pytest.mark.asyncio
async def test_mcp_list_imported_tools_includes_deleted_only_when_requested() -> None:
    class _Result:
        def fetchall(self):
            return []

    class _Session:
        def __init__(self) -> None:
            self.executions: list[tuple[str, dict[str, Any]]] = []

        async def execute(self, statement, params):  # noqa: ANN001
            self.executions.append((str(statement), params))
            return _Result()

    server_id = str(uuid.uuid4())
    active_session = _Session()
    deleted_session = _Session()

    assert await McpService.list_imported_tools(server_id, session=cast(Any, active_session)) == []
    assert (
        await McpService.list_imported_tools(
            server_id,
            include_deleted=True,
            session=cast(Any, deleted_session),
        )
        == []
    )

    active_sql, active_params = active_session.executions[0]
    deleted_sql, deleted_params = deleted_session.executions[0]
    assert "COALESCE(extra_metadata->>'inactive_reason', '') <> :deleted_reason" in active_sql
    assert active_params["deleted_reason"] == TOOL_INACTIVE_REASON_DELETED
    assert "COALESCE(extra_metadata->>'inactive_reason', '') <> :deleted_reason" not in deleted_sql
    assert "deleted_reason" not in deleted_params


@pytest.mark.asyncio
async def test_mcp_batch_imported_tool_counts_use_one_query_and_filter_deleted_tools() -> None:
    class _Result:
        def __init__(self, rows: list[SimpleNamespace]) -> None:
            self._rows = rows

        def fetchall(self) -> list[SimpleNamespace]:
            return self._rows

    class _Session:
        def __init__(self) -> None:
            self.executions: list[tuple[str, dict[str, Any]]] = []

        async def execute(self, statement, params):  # noqa: ANN001
            self.executions.append((str(statement), params))
            return _Result(
                [
                    SimpleNamespace(server_id=server_ids[0], imported_tool_count=2),
                    SimpleNamespace(server_id=server_ids[2], imported_tool_count=1),
                ]
            )

    server_ids = [str(uuid.uuid4()) for _ in range(3)]
    session = _Session()

    counts = await McpService.count_imported_tools_by_server(server_ids, session=cast(Any, session))

    assert counts == {server_ids[0]: 2, server_ids[1]: 0, server_ids[2]: 1}
    assert len(session.executions) == 1
    sql, params = session.executions[0]
    assert "= ANY(CAST(:server_ids AS text[]))" in sql
    assert "COALESCE(extra_metadata->>'inactive_reason', '') <> :deleted_reason" in sql
    assert params == {"server_ids": server_ids, "deleted_reason": TOOL_INACTIVE_REASON_DELETED}


@pytest.mark.parametrize("row_count", [1, 8])
async def test_mcp_catalog_status_reconciliation_uses_one_read_lock_and_bulk_write(row_count: int) -> None:
    server_id = str(uuid.uuid4())
    rows = [
        SimpleNamespace(
            id=str(uuid.uuid4()),
            name=f"mcp_retail_demo_tool_{index}",
            configuration=_stored_mcp_configuration(
                server_id=server_id,
                remote_tool_name=f"tool_{index}",
            ),
        )
        for index in range(row_count)
    ]

    class _Result:
        def __init__(self, result_rows: list[SimpleNamespace] | None = None) -> None:
            self._rows = result_rows or []

        def fetchall(self) -> list[SimpleNamespace]:
            return self._rows

    class _Session:
        def __init__(self) -> None:
            self.executions: list[tuple[str, dict[str, Any]]] = []

        async def execute(self, statement, params):  # noqa: ANN001
            sql = str(statement)
            self.executions.append((sql, params))
            return _Result(rows if "SELECT id, name, configuration" in sql else None)

    session = _Session()

    await McpService.mark_imported_tools_catalog_status(
        server_id,
        catalog_status="needs_review",
        session=cast(Any, session),
    )

    assert len(session.executions) == 3
    assert sum("SELECT id, name, configuration" in sql for sql, _params in session.executions) == 1
    assert sum("pg_advisory_xact_lock" in sql for sql, _params in session.executions) == 1
    bulk_writes = [(sql, params) for sql, params in session.executions if "UPDATE tools AS tool" in sql]
    assert len(bulk_writes) == 1
    assert "jsonb_to_recordset" in bulk_writes[0][0]
    updates = json.loads(bulk_writes[0][1]["updates"])
    assert len(updates) == row_count
    assert {item["configuration"]["mcp"]["catalog_status"] for item in updates} == {"needs_review"}
    assert all(item["configuration"]["require_approval"] is False for item in updates)
    assert all(item["configuration"]["execution_timeout"] == 42.5 for item in updates)
    assert all(item["configuration"]["display_name"].startswith("Display tool_") for item in updates)


async def test_mcp_catalog_discovery_reconciles_active_needs_review_and_unavailable_in_one_bulk_write() -> None:
    server_id = str(uuid.uuid4())
    rows = [
        SimpleNamespace(
            id=str(uuid.uuid4()),
            name=f"mcp_retail_demo_{name}",
            configuration=_stored_mcp_configuration(
                server_id=server_id,
                remote_tool_name=name,
                tool_digest=digest,
                catalog_status=status,
            ),
        )
        for name, digest, status in (
            ("alpha", "a" * 64, "active"),
            ("beta", "a" * 64, "active"),
            ("gamma", "c" * 64, "active"),
            ("delta", "d" * 64, "needs_review"),
        )
    ]
    schema = {"type": "object", "properties": {}, "additionalProperties": False}
    discovery = McpDiscoveryResult(
        server_name="retail_demo",
        server_version="1.0.0",
        protocol_version="2025-11-25",
        tools=[
            DiscoveredMcpTool("alpha", "Alpha", None, schema, None, "a" * 64),
            DiscoveredMcpTool("beta", "Beta", None, schema, None, "b" * 64),
            DiscoveredMcpTool("delta", "Delta", None, schema, None, "d" * 64),
        ],
        catalog_digest="e" * 64,
    )

    class _Result:
        def fetchall(self) -> list[SimpleNamespace]:
            return rows

    class _Session:
        def __init__(self) -> None:
            self.executions: list[tuple[str, dict[str, Any]]] = []

        async def execute(self, statement, params):  # noqa: ANN001
            sql = str(statement)
            self.executions.append((sql, params))
            return _Result()

    session = _Session()

    await McpService.update_server_catalog(server_id, discovery=discovery, session=cast(Any, session))

    assert len(session.executions) == 4
    bulk_params = next(params for sql, params in session.executions if "UPDATE tools AS tool" in sql)
    updates = json.loads(bulk_params["updates"])
    status_by_remote_name = {
        item["configuration"]["mcp"]["remote_tool_name"]: item["configuration"]["mcp"]["catalog_status"]
        for item in updates
    }
    assert status_by_remote_name == {
        "beta": "needs_review",
        "gamma": "unavailable",
        "delta": "active",
    }
    assert all(item["configuration"]["runtime_visibility"] == {"mode": "all"} for item in updates)


async def test_mcp_catalog_status_reconciliation_rejects_all_rows_before_bulk_write() -> None:
    server_id = str(uuid.uuid4())
    rows = [
        SimpleNamespace(
            id=str(uuid.uuid4()),
            name="mcp_retail_demo_valid",
            configuration=_stored_mcp_configuration(server_id=server_id, remote_tool_name="valid"),
        ),
        SimpleNamespace(
            id="malformed-tool",
            name="mcp_retail_demo_malformed",
            configuration={"mcp": {"catalog_status": "active"}},
        ),
    ]

    class _Result:
        def fetchall(self) -> list[SimpleNamespace]:
            return rows

    class _Session:
        def __init__(self) -> None:
            self.statements: list[str] = []

        async def execute(self, statement, _params):  # noqa: ANN001
            self.statements.append(str(statement))
            return _Result()

    session = _Session()

    with pytest.raises(McpServiceError, match="malformed-tool.*Missing configuration.mcp keys"):
        await McpService.mark_imported_tools_catalog_status(
            server_id,
            catalog_status="needs_review",
            session=cast(Any, session),
        )

    assert sum("UPDATE tools AS tool" in sql for sql in session.statements) == 0


@pytest.mark.asyncio
async def test_mcp_batch_visible_credential_summaries_use_one_query_and_preserve_order() -> None:
    caller_user_id = "auth0|batch-visible-user"
    server_ids = [str(uuid.uuid4()) for _ in range(3)]

    class _Result:
        def fetchall(self) -> list[SimpleNamespace]:
            return [
                SimpleNamespace(
                    server_id=server_ids[0],
                    credential_scope="tenant",
                    user_id=None,
                    auth_type="none",
                    status="active",
                    background_safe=True,
                    refreshable=False,
                ),
                SimpleNamespace(
                    server_id=server_ids[0],
                    credential_scope="user",
                    user_id=caller_user_id,
                    auth_type="oauth",
                    status="needs_reauth",
                    background_safe=False,
                    refreshable=True,
                ),
                SimpleNamespace(
                    server_id=server_ids[2],
                    credential_scope="tenant",
                    user_id=None,
                    auth_type="none",
                    status="active",
                    background_safe=True,
                    refreshable=False,
                ),
            ]

    class _Session:
        def __init__(self) -> None:
            self.executions: list[tuple[str, dict[str, Any]]] = []

        async def execute(self, statement, params):  # noqa: ANN001
            self.executions.append((str(statement), params))
            return _Result()

    session = _Session()

    summaries = await McpService.list_visible_credential_summaries_by_server(
        server_ids=server_ids,
        user_id=caller_user_id,
        session=cast(Any, session),
    )

    assert list(summaries) == server_ids
    assert [summary.credential_scope for summary in summaries[server_ids[0]]] == ["tenant", "user"]
    assert summaries[server_ids[1]] == []
    assert [summary.credential_scope for summary in summaries[server_ids[2]]] == ["tenant"]
    assert all(not hasattr(summary, "encrypted_payload") for group in summaries.values() for summary in group)
    assert len(session.executions) == 1
    sql, params = session.executions[0]
    assert "server_id = ANY(CAST(:server_ids AS uuid[]))" in sql
    assert "credential_scope = 'tenant'" in sql
    assert "credential_scope = 'user' AND user_id = CAST(:user_id AS text)" in sql
    assert "encrypted_payload" not in sql
    assert "ORDER BY server_id ASC, credential_scope ASC, created_at DESC" in sql
    assert params == {"server_ids": server_ids, "user_id": caller_user_id}


@pytest.mark.asyncio
async def test_mcp_service_create_wraps_server_record_validation_errors() -> None:
    with pytest.raises(McpServiceError, match="default_credential_scope must be included"):
        await McpService.create_server(
            name="retail_demo",
            display_name="Retail Demo",
            endpoint_url="https://mcpdemo.tools/mcp",
            allowed_credential_scopes=("tenant",),
            default_credential_scope="user",
        )


@pytest.mark.asyncio
async def test_mcp_service_import_rejects_non_string_policy() -> None:
    with pytest.raises(McpServiceError, match="credential_scope_policy is not supported"):
        await McpService.import_tool(
            server_id=str(uuid.uuid4()),
            remote_tool_name="return_policy",
            created_by_user_id="auth0|admin",
            credential_scope_policy=["tenant_required"],  # type: ignore[arg-type]
        )


@pytest.mark.asyncio
async def test_mcp_service_import_rejects_invalid_remote_tool_name() -> None:
    with pytest.raises(McpServiceError, match="remote_tool_name must be a non-empty unpadded string"):
        await McpService.import_tool(
            server_id=str(uuid.uuid4()),
            remote_tool_name=" return_policy ",
            created_by_user_id="auth0|admin",
            credential_scope_policy="tenant_required",
        )


@pytest.mark.asyncio
async def test_mcp_service_rejects_credentials_for_disallowed_server_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _get_server(server_id: str, *, session=None):  # noqa: ANN001
        return _server(allowed_credential_scopes=("tenant",))

    monkeypatch.setattr(McpService, "get_server", _get_server)

    with pytest.raises(McpServiceError, match="allowed scopes: tenant"):
        await McpService.upsert_credential(
            server_id=str(uuid.uuid4()),
            credential_scope="user",
            user_id="auth0|user",
            auth_type="none",
            payload=None,
        )


@pytest.mark.asyncio
async def test_mcp_service_upsert_credential_uses_atomic_conflict_update(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _server()

    async def _get_server(server_id: str, *, session=None):  # noqa: ANN001
        assert server_id == server.id
        return server

    class _Result:
        def fetchone(self):
            return SimpleNamespace(
                id=str(uuid.uuid4()),
                server_id=server.id,
                credential_scope="tenant",
                user_id=None,
                auth_type="none",
                encrypted_payload=None,
                status="active",
                background_safe=False,
                refreshable=False,
            )

    class _Session:
        def __init__(self) -> None:
            self.statements: list[str] = []

        async def execute(self, statement, _params):  # noqa: ANN001
            self.statements.append(str(statement))
            return _Result()

    monkeypatch.setattr(McpService, "get_server", _get_server)
    session = _Session()

    credential = await McpService.upsert_credential(
        server_id=server.id,
        credential_scope="tenant",
        user_id=None,
        auth_type="none",
        payload=None,
        session=cast(Any, session),
    )

    assert credential.credential_scope == "tenant"
    assert len(session.statements) == 1
    assert "ON CONFLICT (server_id, credential_scope, (COALESCE(user_id, ''))) DO UPDATE" in session.statements[0]
    assert "DELETE FROM mcp_credentials" not in session.statements[0]


@pytest.mark.asyncio
async def test_mcp_service_rejects_padded_runtime_user_id() -> None:
    with pytest.raises(McpServiceError, match="non-empty unpadded user_id"):
        await McpService.get_runtime_credential(
            server_id=str(uuid.uuid4()),
            credential_scope="user",
            user_id=" auth0|user ",
        )


@pytest.mark.asyncio
async def test_mcp_service_rejects_padded_user_credential_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _get_server(server_id: str, *, session=None):  # noqa: ANN001
        return _server(allowed_credential_scopes=("user",))

    monkeypatch.setattr(McpService, "get_server", _get_server)

    with pytest.raises(McpServiceError, match="non-empty unpadded user_id"):
        await McpService.upsert_credential(
            server_id=str(uuid.uuid4()),
            credential_scope="user",
            user_id=" auth0|user ",
            auth_type="none",
            payload=None,
        )


@pytest.mark.asyncio
async def test_mcp_service_rejects_non_boolean_background_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _get_server(server_id: str, *, session=None):  # noqa: ANN001
        return _server(allowed_credential_scopes=("tenant",))

    monkeypatch.setattr(McpService, "get_server", _get_server)

    with pytest.raises(McpServiceError, match="background_safe must be a boolean"):
        await McpService.upsert_credential(
            server_id=str(uuid.uuid4()),
            credential_scope="tenant",
            user_id=None,
            auth_type="none",
            payload=None,
            background_safe="true",  # type: ignore[arg-type]
        )


@pytest.mark.asyncio
async def test_mcp_service_import_requires_discovered_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _get_server(server_id: str, *, session=None):  # noqa: ANN001
        return _server(last_catalog=None)

    monkeypatch.setattr(McpService, "get_server", _get_server)

    with pytest.raises(McpServiceError, match="Discover the MCP server catalog"):
        await McpService.import_tool(
            server_id=str(uuid.uuid4()),
            remote_tool_name="return_policy",
            created_by_user_id="auth0|admin",
            credential_scope_policy="tenant_required",
        )


@pytest.mark.asyncio
async def test_mcp_service_import_rejects_malformed_stored_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    catalog = {
        "tools": [
            {
                "description": "Return policy",
                "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
                "remote_tool_name": "return_policy",
                "title": "Return policy",
            }
        ]
    }

    async def _get_server(server_id: str, *, session=None):  # noqa: ANN001
        return _server(allowed_credential_scopes=("tenant",), last_catalog=catalog)

    monkeypatch.setattr(McpService, "get_server", _get_server)

    with pytest.raises(McpServiceError, match="missing required fields"):
        await McpService.import_tool(
            server_id=str(uuid.uuid4()),
            remote_tool_name="return_policy",
            created_by_user_id="auth0|admin",
            credential_scope_policy="tenant_required",
        )


@pytest.mark.asyncio
async def test_mcp_service_import_wraps_tool_creation_validation_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    catalog = {
        "tools": [
            {
                "description": "Return policy",
                "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
                "output_schema": None,
                "remote_tool_name": "return_policy",
                "title": "Return policy",
                "tool_digest": "c" * 64,
            }
        ]
    }

    async def _get_server(server_id: str, *, session=None):  # noqa: ANN001
        return _server(allowed_credential_scopes=("tenant",), last_catalog=catalog)

    async def _create_mcp_tool(**_kwargs: Any) -> None:
        raise ValueError("tool configuration failed validation")

    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(ToolService, "create_mcp_tool", _create_mcp_tool)

    with pytest.raises(McpServiceError, match="tool configuration failed validation"):
        await McpService.import_tool(
            server_id=str(uuid.uuid4()),
            remote_tool_name="return_policy",
            created_by_user_id="auth0|admin",
            credential_scope_policy="tenant_required",
        )


@pytest.mark.asyncio
async def test_mcp_service_import_rejects_policy_not_allowed_by_server(monkeypatch: pytest.MonkeyPatch) -> None:
    catalog = {
        "tools": [
            {
                "description": "Return policy",
                "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
                "output_schema": None,
                "remote_tool_name": "return_policy",
                "title": "Return policy",
                "tool_digest": "c" * 64,
            }
        ]
    }

    async def _get_server(server_id: str, *, session=None):  # noqa: ANN001
        return _server(allowed_credential_scopes=("tenant",), last_catalog=catalog)

    monkeypatch.setattr(McpService, "get_server", _get_server)

    with pytest.raises(McpServiceError, match="requires unavailable MCP credential scopes"):
        await McpService.import_tool(
            server_id=str(uuid.uuid4()),
            remote_tool_name="return_policy",
            created_by_user_id="auth0|admin",
            credential_scope_policy="user_required",
        )


# --------------------------------------------------------------------------- #
# oauth runtime: pre-call refresh + 401/403 handling
# --------------------------------------------------------------------------- #


def _oauth_credential(
    server_id: str, *, expires_in_seconds: int, refreshable: bool = True, status: str = "active"
) -> McpCredentialRecord:
    from datetime import timedelta

    from framework.utils.datetime_utils import utc_now_naive

    expiry = utc_now_naive() + timedelta(seconds=expires_in_seconds)
    payload = {
        "tokens": {
            "access_token": "access-token-value",
            "token_type": "Bearer",
            "refresh_token": "refresh-token-value",
            "expires_at": expiry.replace(microsecond=0).isoformat() + "+00:00",
        },
        "client_info": {"client_id": "client-abc", "redirect_uris": ["https://app.example.com/cb"]},
        "authorization_server": "https://auth.test/",
        "resource": "https://mcpdemo.tools/mcp",
        "token_endpoint": "https://auth.test/token",
    }
    return McpCredentialRecord(
        id=str(uuid.uuid4()),
        server_id=server_id,
        credential_scope="tenant",
        user_id=None,
        auth_type="oauth",
        encrypted_payload=encrypt_mcp_credential_payload(payload),
        status=status,
        background_safe=True,
        refreshable=refreshable,
        token_expires_at=expiry,
    )


class _RaisingMcpClient:
    def __init__(self, error: McpClientError) -> None:
        self.error = error
        self.calls = 0

    async def call_tool(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        raise self.error


@pytest.mark.asyncio
async def test_mcp_oauth_pre_call_refresh_for_expiring_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    try:
        from framework.mcp import runtime_tool as runtime_module
        from framework.models.executable import ExecutionContext

        result = {"content": [], "structuredContent": None, "isError": False}
        fake_client = _FakeMcpClient(result)
        server = _server(allowed_credential_scopes=("tenant",))
        expiring = _oauth_credential(server.id, expires_in_seconds=10)
        refreshed = _oauth_credential(server.id, expires_in_seconds=3600)
        refresh_calls: list[str] = []

        async def _get_server(server_id: str, *, session=None):  # noqa: ANN001
            return server

        async def _get_runtime_credential(**_kwargs: Any) -> McpCredentialRecord:
            return expiring

        async def _refresh(*, server, credential, reason, **_kwargs):  # noqa: ANN001
            refresh_calls.append(reason)
            return refreshed

        monkeypatch.setattr(McpService, "get_server", _get_server)
        monkeypatch.setattr(McpService, "get_runtime_credential", _get_runtime_credential)
        monkeypatch.setattr(runtime_module, "refresh_oauth_credential", _refresh)

        tool = McpTool(
            name="mcp_retail_demo_return_policy",
            description="Return policy",
            mcp_config=_config(server_id=server.id),
            require_approval=False,
            client=fake_client,
        )
        context = ExecutionContext(call_id="mcp_call_oauth", tenant_id="agentflow")

        out = await tool._execute_with_retry(
            {},
            context,
            runtime=build_tool_runtime_context(call_id="mcp_call_oauth", tenant_id="agentflow"),
        )

        assert out == result
        assert refresh_calls == ["runtime_pre_call"]
        # Headers were built from the REFRESHED record's access token.
        assert fake_client.calls[0]["headers"] == {"Authorization": "Bearer access-token-value"}
    finally:
        get_encryption_service.cache_clear()


@pytest.mark.asyncio
async def test_mcp_oauth_401_flips_needs_reauth_and_maps_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    try:
        from framework.models.executable import ExecutionContext

        server = _server(allowed_credential_scopes=("tenant",))
        credential = _oauth_credential(server.id, expires_in_seconds=3600)
        flipped: list[str] = []

        async def _get_server(server_id: str, *, session=None):  # noqa: ANN001
            return server

        async def _get_runtime_credential(**_kwargs: Any) -> McpCredentialRecord:
            return credential

        async def _set_needs_reauth(*, server_id, credential_id, session=None):  # noqa: ANN001
            flipped.append(credential_id)
            return True

        monkeypatch.setattr(McpService, "get_server", _get_server)
        monkeypatch.setattr(McpService, "get_runtime_credential", _get_runtime_credential)
        monkeypatch.setattr(McpService, "set_credential_needs_reauth", staticmethod(_set_needs_reauth))

        tool = McpTool(
            name="mcp_retail_demo_return_policy",
            description="Return policy",
            mcp_config=_config(server_id=server.id),
            require_approval=False,
            client=_RaisingMcpClient(McpClientError("rejected", status_code=401)),
        )
        context = ExecutionContext(call_id="mcp_call_401", tenant_id="agentflow")

        with pytest.raises(ToolExecutionError) as exc_info:
            await tool._execute_with_retry(
                {},
                context,
                runtime=build_tool_runtime_context(call_id="mcp_call_401", tenant_id="agentflow"),
            )

        assert exc_info.value.error_type == "MCP_REAUTH_REQUIRED"
        assert "a tenant admin must re-authorize" in exc_info.value.message
        assert exc_info.value.details["credential_scope"] == "tenant"
        assert flipped == [credential.id]
    finally:
        get_encryption_service.cache_clear()


@pytest.mark.asyncio
async def test_mcp_oauth_already_needs_reauth_maps_error_without_remote_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    try:
        from framework.models.executable import ExecutionContext

        server = _server(allowed_credential_scopes=("tenant",))
        # Unexpired token: the 401 flip (not expiry) killed this grant, so the
        # reauth signal must not depend on oauth_token_needs_refresh.
        credential = _oauth_credential(server.id, expires_in_seconds=3600, status="needs_reauth")

        async def _get_server(server_id: str, *, session=None):  # noqa: ANN001
            return server

        async def _get_runtime_credential(**_kwargs: Any) -> McpCredentialRecord:
            return credential

        monkeypatch.setattr(McpService, "get_server", _get_server)
        monkeypatch.setattr(McpService, "get_runtime_credential", _get_runtime_credential)

        client = _RaisingMcpClient(McpClientError("must not be reached"))
        tool = McpTool(
            name="mcp_retail_demo_return_policy",
            description="Return policy",
            mcp_config=_config(server_id=server.id),
            require_approval=False,
            client=client,
        )
        context = ExecutionContext(call_id="mcp_call_dead_grant", tenant_id="agentflow")

        with pytest.raises(ToolExecutionError) as exc_info:
            await tool._execute_with_retry(
                {},
                context,
                runtime=build_tool_runtime_context(call_id="mcp_call_dead_grant", tenant_id="agentflow"),
            )

        assert exc_info.value.error_type == "MCP_REAUTH_REQUIRED"
        assert "a tenant admin must re-authorize" in exc_info.value.message
        assert exc_info.value.details["credential_scope"] == "tenant"
        assert client.calls == 0
    finally:
        get_encryption_service.cache_clear()


@pytest.mark.asyncio
async def test_mcp_oauth_403_does_not_flip_status(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    try:
        from framework.models.executable import ExecutionContext

        server = _server(allowed_credential_scopes=("tenant",))
        credential = _oauth_credential(server.id, expires_in_seconds=3600)
        flipped: list[str] = []

        async def _get_server(server_id: str, *, session=None):  # noqa: ANN001
            return server

        async def _get_runtime_credential(**_kwargs: Any) -> McpCredentialRecord:
            return credential

        async def _set_needs_reauth(*, server_id, credential_id, session=None):  # noqa: ANN001
            flipped.append(credential_id)  # pragma: no cover - must not fire for 403
            return True

        monkeypatch.setattr(McpService, "get_server", _get_server)
        monkeypatch.setattr(McpService, "get_runtime_credential", _get_runtime_credential)
        monkeypatch.setattr(McpService, "set_credential_needs_reauth", staticmethod(_set_needs_reauth))

        tool = McpTool(
            name="mcp_retail_demo_return_policy",
            description="Return policy",
            mcp_config=_config(server_id=server.id),
            require_approval=False,
            client=_RaisingMcpClient(McpClientError("forbidden", status_code=403)),
        )
        context = ExecutionContext(call_id="mcp_call_403", tenant_id="agentflow")

        with pytest.raises(ToolExecutionError) as exc_info:
            await tool._execute_with_retry(
                {},
                context,
                runtime=build_tool_runtime_context(call_id="mcp_call_403", tenant_id="agentflow"),
            )

        # 403 is a permission decision: generic error, status untouched.
        assert exc_info.value.error_type == "MCP_EXECUTION_ERROR"
        assert flipped == []
    finally:
        get_encryption_service.cache_clear()
