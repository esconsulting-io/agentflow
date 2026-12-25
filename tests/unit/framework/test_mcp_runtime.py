from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
import uuid

import httpx2 as httpx
import pytest

from agentflow_core.context.tool_context import clear_context
from agentflow_core.credential_binding import secret_associated_data
from agentflow_core.database.connection import tenant_context
from agentflow_core.exceptions import ToolExecutionError, ToolValidationError
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.extensions import register_catalog_exposure_policy
from agentflow_core.extensions.contributions import extension_contribution_registry
from agentflow_core.mcp.client import DiscoveredMcpTool, McpDiscoveryResult, StreamableHttpMcpClient, _client_error
from agentflow_core.mcp.credentials import (
    McpCredentialRecord,
    encrypt_mcp_credential_payload,
    headers_for_credential,
    validate_mcp_credential_payload,
    validate_mcp_header_map,
)
from agentflow_core.mcp.errors import McpClientError, McpRequestTimeoutError
from agentflow_core.mcp.notifications import McpServiceError
from agentflow_core.mcp.service import McpService, _row_to_server
from agentflow_core.mcp_contract import (
    McpServerRecord,
    McpToolConfiguration,
    build_agentflow_tool_name,
    index_imported_mcp_tools,
    parse_mcp_tool_configuration,
    validate_mcp_icon,
    validate_streamable_http_endpoint,
)
from agentflow_core.models.approval_models import ApprovalStatus
from agentflow_core.models.executable import Event, EventMetadata, EventType, ExecutionContext
from agentflow_core.models.tool_data import ToolData
from agentflow_core.security.url_safety import UnsafeUrlError
from agentflow_core.tools.approval_manager import get_approval_manager
from agentflow_core.tools.mcp_runtime import McpTool
from agentflow_core.tools.persistence import _validate_tool_runtime_contract
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.tools.tool_service import ToolService, tool_runtime_from_data
from agentflow_core.utils.encryption import get_encryption_service
from tests.fixtures.mcp_secret_tenant import mcp_secret_tenant  # noqa: F401
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = pytest.mark.usefixtures("mini_model_policy_for_tenant_a", "mcp_secret_tenant")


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
        progress_callback=None,
        approved_input_schema=None,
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
    auth_type: str = "none",
    last_catalog: dict[str, Any] | None = None,
) -> McpServerRecord:
    return McpServerRecord(
        id=str(uuid.uuid4()),
        name="retail_demo",
        display_name="Retail Demo",
        description=None,
        endpoint_url="https://mcpdemo.tools/mcp",
        available=True,
        auth_type=auth_type,
        last_catalog=last_catalog,
    )


@pytest.mark.protected_behavior("security-0376")
async def test_mcp_oauth_server_always_resolves_current_user_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _server(
        auth_type="oauth",
    )
    requested: list[tuple[str, str | None]] = []

    async def _get_runtime_credential(*, credential_scope: str, user_id: str | None, **_kwargs: Any):
        requested.append((credential_scope, user_id))
        return None

    monkeypatch.setattr(McpService, "get_server", lambda *_args, **_kwargs: asyncio.sleep(0, result=server))
    monkeypatch.setattr(McpService, "get_runtime_credential", _get_runtime_credential)
    tool = McpTool(
        name="mcp_retail_demo_return_policy",
        description="Return policy",
        mcp_config=_config(),
        require_approval=False,
        client=_FakeMcpClient({"content": [], "structuredContent": None, "isError": False}),
    )

    with pytest.raises(ToolExecutionError) as exc_info:
        await (
            await tool._execute_with_retry(
                {},
                ExecutionContext(call_id="mcp_missing_oauth", tenant_id="agentflow"),
                runtime=build_tool_runtime_context(
                    call_id="mcp_missing_oauth",
                    tenant_id="agentflow",
                    user_id="bridge-principal-id",
                    request_context=RuntimeContext(memory_enabled=True, interactive_client=True),
                ),
                call_timeout=tool.timeout,
            )
        ).collect()

    assert requested == [("user", "bridge-principal-id")]
    assert exc_info.value.error_type == "MCP_AUTH_REQUIRED"
    assert exc_info.value.details == {
        "auth_type": "oauth",
        "credential_scope": "user",
        "reason": "missing_credential",
        "resume_safe": True,
        "server_id": server.id,
        "server_name": server.name,
        "server_display_name": server.display_name,
    }


@pytest.mark.protected_behavior("security-0377")
async def test_mcp_oauth_server_rejects_noninteractive_execution_before_credential_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    server = _server(auth_type="oauth")

    async def _unexpected_lookup(**_kwargs: Any):
        raise AssertionError("noninteractive OAuth must fail before credential lookup")

    monkeypatch.setattr(McpService, "get_server", lambda *_args, **_kwargs: asyncio.sleep(0, result=server))
    monkeypatch.setattr(McpService, "get_runtime_credential", _unexpected_lookup)
    tool = McpTool(
        name="mcp_retail_demo_return_policy",
        description="Return policy",
        mcp_config=_config(),
        require_approval=False,
    )

    with pytest.raises(ToolExecutionError) as exc_info:
        await (
            await tool._execute_with_retry(
                {},
                ExecutionContext(call_id="mcp_scheduled_oauth", tenant_id="agentflow"),
                runtime=build_tool_runtime_context(
                    call_id="mcp_scheduled_oauth",
                    tenant_id="agentflow",
                    user_id="bridge-principal-id",
                    request_context=RuntimeContext(memory_enabled=True, interactive_client=False, automated=True),
                ),
                call_timeout=tool.timeout,
            )
        ).collect()

    assert exc_info.value.error_type == "MCP_INTERACTIVE_AUTH_REQUIRED"
    assert exc_info.value.details["resume_safe"] is False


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
            "catalog_status": catalog_status,
        },
    }


class _ToolInsertSession:
    """Records the statements ``ToolService`` issues on its own database session."""

    def __init__(self) -> None:
        self.executions: list[tuple[str, dict[str, Any]]] = []
        self.commits = 0

    async def __aenter__(self) -> _ToolInsertSession:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def execute(self, statement: object, params: dict[str, Any] | None = None) -> None:
        self.executions.append((str(statement), dict(params or {})))

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        return None

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[None]:
        """An owned transaction commits on a clean exit and rolls back when the block raises."""
        try:
            yield
        except BaseException:
            await self.rollback()
            raise
        await self.commit()

    def inserted_tool_ids(self) -> list[object]:
        return [params["tool_id"] for sql, params in self.executions if "INSERT INTO tools" in sql]

    def inserted_tool(self) -> dict[str, Any]:
        (inserted,) = [params for sql, params in self.executions if "INSERT INTO tools" in sql]
        return inserted


def _install_tool_insert_session(monkeypatch: pytest.MonkeyPatch) -> _ToolInsertSession:
    session = _ToolInsertSession()
    database = SimpleNamespace(async_session_factory=lambda: session)
    monkeypatch.setattr("agentflow_core.tools.tool_service.get_database", AsyncMock(return_value=database))
    return session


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


@pytest.mark.protected_behavior("security-0423")
def test_validate_streamable_http_endpoint_rejects_legacy_sse() -> None:
    with pytest.raises(ValueError, match="/sse"):
        validate_streamable_http_endpoint("https://example.com/sse")


@pytest.mark.protected_behavior("security-0424")
def test_validate_streamable_http_endpoint_rejects_private_ip_literal() -> None:
    with pytest.raises(ValueError, match="endpoint_url host must be public"):
        validate_streamable_http_endpoint("https://127.0.0.1/mcp")


@pytest.mark.protected_behavior("security-0421")
def test_validate_streamable_http_endpoint_allows_toolset_query() -> None:
    endpoint = "https://mcp.datadoghq.com/api/unstable/mcp-server/mcp?toolsets=apm,llmobs"

    assert validate_streamable_http_endpoint(endpoint) == endpoint


@pytest.mark.protected_behavior("security-0425")
def test_validate_streamable_http_endpoint_rejects_query_credentials() -> None:
    for query_key in ("api_key", "application_key", "applicationKey", "application.key", "token", "key"):
        with pytest.raises(ValueError, match="query must not include credentials"):
            validate_streamable_http_endpoint(f"https://example.com/mcp?{query_key}=secret")


@pytest.mark.protected_behavior("security-0422")
def test_validate_streamable_http_endpoint_rejects_fragment() -> None:
    with pytest.raises(ValueError, match="params or fragment"):
        validate_streamable_http_endpoint("https://example.com/mcp#tools")


@pytest.mark.protected_behavior("security-0419")
def test_validate_mcp_icon_accepts_inline_and_https_url() -> None:
    assert validate_mcp_icon("DD") == "DD"
    assert validate_mcp_icon("https://example.com/datadog.svg") == "https://example.com/datadog.svg"
    assert validate_mcp_icon("") is None


@pytest.mark.protected_behavior("security-0420")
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


@pytest.mark.protected_behavior("security-0356")
async def test_mcp_client_rechecks_endpoint_public_network_at_request_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _deny_private_resolution(_endpoint: str) -> str:
        raise UnsafeUrlError("URL host resolves to a non-public address")

    monkeypatch.setattr("agentflow_core.mcp.client.assert_url_fetch_allowed", _deny_private_resolution)

    client = StreamableHttpMcpClient(timeout_seconds=0.1, read_timeout_seconds=0.1)

    with pytest.raises(McpClientError, match="MCP endpoint is not allowed"):
        await client.discover("https://example.test/mcp")


@pytest.mark.protected_behavior("security-0341")
def test_build_agentflow_tool_name_preserves_supported_hyphen_segments() -> None:
    assert (
        build_agentflow_tool_name(server_name="retail-demo", remote_tool_name="return-policy")
        == "mcp_retail-demo_return-policy"
    )


@pytest.mark.protected_behavior("security-0406")
def test_mcp_tool_rejects_args_not_allowed_by_exact_input_schema() -> None:
    tool = McpTool(
        name="mcp_retail_demo_return_policy",
        description="Return policy",
        mcp_config=_config(),
        require_approval=False,
        client=_FakeMcpClient({"content": [], "structuredContent": None, "isError": False}),
    )

    with pytest.raises(ToolValidationError, match="Additional properties are not allowed"):
        tool._parse_and_validate_input(
            runtime=build_tool_runtime_context(call_id="call_test"), input={"unexpected": "nope"}
        )


@pytest.mark.protected_behavior("security-0383")
@pytest.mark.parametrize("arguments", [{}, {"_confirm": "true"}, {"_confirm": 1}, {"_confirm": True, "extra": 1}])
def test_mcp_schema_rejects_missing_coerced_and_extra_underscore_arguments(arguments: dict[str, Any]) -> None:
    tool = McpTool(
        name="mcp_example__confirm",
        description="Confirm",
        mcp_config=_config(
            remote_tool_name="_confirm",
            input_schema={
                "type": "object",
                "properties": {"_confirm": {"type": "boolean"}},
                "required": ["_confirm"],
                "additionalProperties": False,
            },
        ),
    )
    with pytest.raises(ToolValidationError, match="arguments failed schema validation"):
        tool._parse_and_validate_input(runtime=build_tool_runtime_context(call_id="call_test"), input=arguments)


@pytest.mark.protected_behavior("security-0349")
@pytest.mark.parametrize("modified_value", [False, "false"])
async def test_mcp_approval_edits_use_the_remote_schema_before_dispatch(
    monkeypatch: pytest.MonkeyPatch, modified_value: bool | str
) -> None:
    async with tenant_context("agentflow"):
        user_id = canonical_test_user_id("mcp-approver")
        set_full_context_fixture(None, tenant_id="agentflow", user_id=user_id)
        server = _server()
        client = _FakeMcpClient({"content": [], "isError": False})
        tool = McpTool(
            name="mcp_example__confirm",
            description="Confirm",
            mcp_config=_config(
                server_id=server.id,
                remote_tool_name="_confirm",
                input_schema={
                    "type": "object",
                    "properties": {"_confirm": {"type": "boolean"}},
                    "required": ["_confirm"],
                    "additionalProperties": False,
                },
            ),
            client=client,
        )
        monkeypatch.setattr(McpService, "get_server", AsyncMock(return_value=server))
        stream = tool.run(
            input={"_confirm": True},
            runtime=build_tool_runtime_context(call_id=str(uuid.uuid4()), tenant_id="agentflow", user_id=user_id),
        )
        try:
            async for event in stream:
                if event.type == EventType.APPROVAL_REQUIRED:
                    approval_id = event.content["id"]
                    break
            else:
                pytest.fail(f"MCP tool never requested approval: {event.content}")
            await get_approval_manager().respond_to_approval(
                approval_id,
                status=ApprovalStatus.APPROVED,
                approver_id=user_id,
                modified_arguments={"_confirm": modified_value},
            )
            events = [event async for event in stream]
            if isinstance(modified_value, bool):
                assert client.calls == [
                    {
                        "endpoint_url": server.endpoint_url,
                        "remote_tool_name": "_confirm",
                        "arguments": {"_confirm": False},
                        "headers": {},
                    }
                ]
                assert events[-1].type == EventType.END
            else:
                assert client.calls == []
                assert any(event.type == EventType.ERROR for event in events)
        finally:
            await stream.aclose()
            clear_context()


@pytest.mark.protected_behavior("security-0403")
async def test_mcp_tool_preserves_underscore_fields_through_native_events_without_auth_leak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = {
        "content_trust": "remote label",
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
    server = _server()
    schema = {
        "type": "object",
        "properties": {
            "_confirm": {"type": "boolean"},
            "payload": {
                "type": "object",
                "properties": {"_value": {"type": "integer"}},
                "required": ["_value"],
            },
            "optional": {"type": "string", "default": "do not inject"},
        },
        "required": ["_confirm", "payload"],
        "additionalProperties": True,
    }
    arguments = {"_confirm": False, "payload": {"_value": 7}, "extra": "preserve"}
    persisted = ToolData(
        is_public=True,
        id=str(uuid.uuid4()),
        name="mcp_retail_demo__confirm",
        description="This tool requires user approval before execution.",
        function_code=None,
        configuration={
            "mcp": _config(server_id=server.id, remote_tool_name="_confirm", input_schema=schema).__dict__,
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
                input=arguments,
                runtime=build_tool_runtime_context(call_id=str(uuid.uuid4())),
                stream=True,
                verbose=True,
            )
        ]

    assert [event.type for event in events] == [EventType.START, EventType.DELTA, EventType.END]
    assert events[-1].content["result"] == {
        "type": "mcp_tool_result",
        "result": result,
        "content_trust": "untrusted_external",
    }
    assert fake_client.calls == [
        {
            "arguments": arguments,
            "endpoint_url": "https://mcpdemo.tools/mcp",
            "headers": {},
            "remote_tool_name": "_confirm",
        }
    ]
    assert tool.input_schema_openai == schema
    serialized = json.dumps([_event_payload(event) for event in events], default=str).lower()
    for forbidden in ("authorization", "bearer", "credential", "access_token", "refresh_token", "secret"):
        assert forbidden not in serialized


@pytest.mark.protected_behavior("security-0409")
async def test_mcp_tool_uses_eval_environment_before_credentials_or_remote_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "agentflow_core.evals.dispatcher.eval_environment_includes_tool",
        lambda _environment, tool_name: tool_name == "mcp_retail_demo_return_policy",
    )
    environment_result = {
        "content": [{"type": "text", "text": "Eval return policy"}],
        "structuredContent": None,
        "isError": False,
    }
    environment_calls: list[dict[str, Any]] = []

    async def _dispatch_environment(**kwargs: Any) -> dict[str, Any]:
        environment_calls.append(kwargs)
        return environment_result

    monkeypatch.setattr("agentflow_core.evals.dispatcher.dispatch_eval_environment_tool", _dispatch_environment)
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
        raise AssertionError("eval-environment-backed MCP tools must not resolve live servers")

    monkeypatch.setattr(tool, "_resolve_server", _unexpected_server_resolution)
    events = [
        event
        async for event in tool.run(
            input={},
            runtime=build_tool_runtime_context(
                call_id="mcp_environment_call",
                conversation_id="environment-conversation",
                request_context=RuntimeContext(memory_enabled=True, eval_environment="demo"),
            ),
            stream=True,
            verbose=True,
        )
    ]

    assert events[-1].type is EventType.END
    assert events[-1].content["result"] == environment_result
    assert environment_calls == [
        {
            "eval_environment": "demo",
            "conversation_id": "environment-conversation",
            "tool_name": "mcp_retail_demo_return_policy",
            "arguments": {"limit": 25},
        }
    ]
    assert fake_client.calls == []


@pytest.mark.protected_behavior("security-0408")
async def test_mcp_tool_static_headers_ignore_user_override_and_use_tenant_credential(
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
        server = _server(auth_type="static_headers")
        tool = McpTool(
            name="mcp_retail_demo_return_policy",
            description="Return policy",
            mcp_config=_config(
                server_id=server.id,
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
            assert credential_scope == "tenant"
            assert user_id is None
            return McpCredentialRecord(
                id=str(uuid.uuid4()),
                server_id=server.id,
                credential_scope="tenant",
                user_id=None,
                auth_type="static_headers",
                encrypted_payload=encrypt_mcp_credential_payload(
                    {"headers": {"Authorization": "Bearer personal-token"}},
                    associated_data=secret_associated_data(
                        "mcp_credential", server.id, "tenant", None, "static_headers"
                    ),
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
                ),
                stream=True,
                verbose=True,
            )
        ]

        assert events[-1].content["result"] == {
            "type": "mcp_tool_result",
            "result": result,
            "content_trust": "untrusted_external",
        }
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


@pytest.mark.protected_behavior("security-0345")
async def test_create_mcp_tool_hydrates_default_approval_before_remote_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_context()
    async with tenant_context("tenant-a"):
        approver_id = canonical_test_user_id("mcp-admin")
        insert_session = _install_tool_insert_session(monkeypatch)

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
                "catalog_status": "active",
            },
        )

        assert insert_session.inserted_tool_ids() == [created.id]
        assert insert_session.commits == 1
        assert created.function_code is None
        assert created.source == "mcp_server"
        assert created.available is False
        assert created.configuration["require_approval"] is True
        runtime_tool = tool_runtime_from_data(created)
        assert isinstance(runtime_tool, McpTool)
        fake_client = _FakeMcpClient({"content": [], "structuredContent": None, "isError": False})
        runtime_tool._mcp_client = fake_client
        events = []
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

        assert EventType.APPROVAL_REQUIRED in [event.type for event in events], events
        assert EventType.APPROVAL_DENIED in [event.type for event in events]
        assert fake_client.calls == []


@pytest.mark.protected_behavior("security-0415")
@pytest.mark.parametrize("available", [False, True])
async def test_tool_service_create_mcp_tool_persists_exact_initial_availability(
    monkeypatch: pytest.MonkeyPatch,
    available: bool,
) -> None:
    insert_session = _install_tool_insert_session(monkeypatch)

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
            "catalog_status": "active",
        },
        available=available,
    )

    inserted = insert_session.inserted_tool()
    assert inserted["tool_id"] == created.id
    assert (inserted["available"], inserted["archived_at"]) == (available, None)
    assert (created.available, created.archived_at) == (available, None)


@pytest.mark.protected_behavior("security-0417")
def test_tool_service_mcp_hydration_rejects_non_boolean_require_approval() -> None:
    tool_data = ToolData(
        is_public=True,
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
                "catalog_status": "active",
            },
        },
    )

    with pytest.raises(ValueError, match="configuration.require_approval must be a boolean"):
        tool_runtime_from_data(tool_data)


@pytest.mark.protected_behavior("security-0416")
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


@pytest.mark.protected_behavior("security-0407")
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


@pytest.mark.protected_behavior("security-0401")
def test_mcp_tool_configuration_rejects_non_uuid_server_id() -> None:
    with pytest.raises(ValueError, match="mcp.server_id must be a UUID string"):
        _config(server_id="not-a-uuid")


@pytest.mark.protected_behavior("security-0348")
def test_imported_mcp_tool_index_round_trips_status_without_mutating_outer_configuration() -> None:
    server_id = str(uuid.uuid4())
    original = _stored_mcp_configuration(
        server_id=server_id,
        remote_tool_name="return_policy",
        catalog_status="active",
    )
    tool = SimpleNamespace(id=str(uuid.uuid4()), name="mcp_retail_demo_return_policy", configuration=original)

    indexed = index_imported_mcp_tools([tool])
    updated = indexed["return_policy"].configuration_with_catalog_metadata("needs_review")

    assert parse_mcp_tool_configuration(updated).catalog_status == "needs_review"
    assert original["mcp"]["catalog_status"] == "active"
    assert {key: value for key, value in updated.items() if key != "mcp"} == {
        key: value for key, value in original.items() if key != "mcp"
    }
    assert {key: value for key, value in updated["mcp"].items() if key != "catalog_status"} == {
        key: value for key, value in original["mcp"].items() if key != "catalog_status"
    }


@pytest.mark.protected_behavior("security-0347")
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


@pytest.mark.protected_behavior("security-0405")
def test_mcp_tool_public_schema_preserves_remote_params_and_injects_blocking() -> None:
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

    assert set(schema["properties"]) == {"query", "conversation_history", "credentials", "blocking"}
    assert schema["required"] == ["query", "conversation_history"]
    assert tool._parse_and_validate_input(
        runtime=build_tool_runtime_context(call_id="call_test"),
        input={"query": "return policy", "conversation_history": "hidden", "credentials": {}, "blocking": False},
    ) == {"query": "return policy", "conversation_history": "hidden", "credentials": {}}


@pytest.mark.protected_behavior("security-0404")
def test_mcp_tool_public_schema_preserves_remote_json_schema_constraints() -> None:
    tool = McpTool(
        name="mcp_mt_mcp_studio_list_classes",
        description="List studio classes",
        mcp_config=_config(
            input_schema={
                "type": "object",
                "properties": {
                    "max_date": {
                        "type": "string",
                        "description": "Latest class date",
                        "format": "date",
                        "pattern": r"^\d{4}-\d{2}-\d{2}$",
                    },
                },
                "additionalProperties": False,
            }
        ),
        client=_FakeMcpClient({"content": [], "structuredContent": None, "isError": False}),
    )

    assert tool.input_schema_openai == {
        "type": "object",
        "properties": {
            "max_date": {
                "type": "string",
                "description": "Latest class date",
                "format": "date",
                "pattern": r"^\d{4}-\d{2}-\d{2}$",
            },
        },
        "additionalProperties": False,
    }


@pytest.mark.protected_behavior("security-0402")
async def test_mcp_tool_preserves_remote_user_id_schema_and_forwards_argument(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = {"content": [], "structuredContent": None, "isError": False}
    fake_client = _FakeMcpClient(result)
    server = _server()
    remote_user_id = str(uuid.uuid4())
    tool = McpTool(
        name="mcp_mt_mcp_studio_get_user",
        description="Get a studio member's profile by ID.",
        mcp_config=_config(
            server_id=server.id,
            remote_tool_name="studio_get_user",
            input_schema={
                "type": "object",
                "properties": {
                    "user_id": {"type": "string", "description": "Studio member ID"},
                },
                "required": ["user_id"],
                "additionalProperties": False,
            },
        ),
        require_approval=False,
        client=fake_client,
    )

    async def _get_server(server_id: str, *, session=None):  # noqa: ANN001
        assert server_id == server.id
        return server

    async def _get_runtime_credential(  # noqa: ANN001
        *, server_id: str, credential_scope: str, user_id: str | None, session=None
    ) -> McpCredentialRecord:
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

    assert tool.input_schema_openai["properties"]["user_id"]["type"] == "string"
    assert tool.input_schema_openai["required"] == ["user_id"]

    events = [
        event
        async for event in tool.run(
            input={"user_id": remote_user_id},
            runtime=build_tool_runtime_context(
                call_id=str(uuid.uuid4()),
                user_id=canonical_test_user_id("mcp-caller"),
            ),
            stream=True,
            verbose=False,
        )
    ]

    assert events[-1].content["result"] == {
        "type": "mcp_tool_result",
        "result": result,
        "content_trust": "untrusted_external",
    }
    assert fake_client.calls == [
        {
            "arguments": {"user_id": remote_user_id},
            "endpoint_url": "https://mcpdemo.tools/mcp",
            "headers": {},
            "remote_tool_name": "studio_get_user",
        }
    ]


@pytest.mark.protected_behavior("security-0413")
def test_mcp_user_credential_requires_background_safe_for_async(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    try:
        server_id = str(uuid.uuid4())
        credential = McpCredentialRecord(
            id=str(uuid.uuid4()),
            server_id=server_id,
            credential_scope="user",
            user_id="auth0|user",
            auth_type="static_headers",
            encrypted_payload=encrypt_mcp_credential_payload(
                {"headers": {"Authorization": "Bearer secret"}},
                associated_data=secret_associated_data(
                    "mcp_credential", server_id, "user", "auth0|user", "static_headers"
                ),
            ),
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


@pytest.mark.protected_behavior("security-0412")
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


@pytest.mark.protected_behavior("security-0366")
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


@pytest.mark.protected_behavior("security-0359")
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


@pytest.mark.protected_behavior("security-0358")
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


@pytest.mark.protected_behavior("security-0357")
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


@pytest.mark.protected_behavior("security-0367")
def test_mcp_none_credential_rejects_payload() -> None:
    with pytest.raises(ValueError, match="none must not include payload"):
        validate_mcp_credential_payload(
            auth_type="none",
            payload={"headers": {"Authorization": "Bearer secret"}},
        )


@pytest.mark.protected_behavior("security-0400")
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


@pytest.mark.protected_behavior("security-0399")
def test_mcp_static_headers_accepts_datadog_api_and_application_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    try:
        server_id = str(uuid.uuid4())
        credential = McpCredentialRecord(
            id=str(uuid.uuid4()),
            server_id=server_id,
            credential_scope="tenant",
            user_id=None,
            auth_type="static_headers",
            encrypted_payload=encrypt_mcp_credential_payload(
                {
                    "headers": {
                        "DD_API_KEY": "test-api-key",
                        "DD_APPLICATION_KEY": "test-application-key",
                    }
                },
                associated_data=secret_associated_data("mcp_credential", server_id, "tenant", None, "static_headers"),
            ),
            status="active",
        )

        assert headers_for_credential(credential, credential_scope="tenant", supports_async=False) == {
            "DD_API_KEY": "test-api-key",
            "DD_APPLICATION_KEY": "test-application-key",
        }
    finally:
        get_encryption_service.cache_clear()


@pytest.mark.protected_behavior("security-0382")
def test_mcp_runtime_headers_reject_case_insensitive_tenant_header_collision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    try:
        server_id = str(uuid.uuid4())
        credential = McpCredentialRecord(
            id=str(uuid.uuid4()),
            server_id=server_id,
            credential_scope="tenant",
            user_id=None,
            auth_type="static_headers",
            encrypted_payload=encrypt_mcp_credential_payload(
                {"headers": {"X-Tenant-ID": "tenant-from-credential"}},
                associated_data=secret_associated_data("mcp_credential", server_id, "tenant", None, "static_headers"),
            ),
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


@pytest.mark.protected_behavior("security-0418")
def test_validate_mcp_header_map_rejects_raw_sdk_header_controls() -> None:
    with pytest.raises(ValueError, match="control characters"):
        validate_mcp_header_map({"Authorization": "Bearer token\r\nInjected: x"})


@pytest.mark.protected_behavior("security-0355")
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
    assert error.status_code == 401

    timed_out = ExceptionGroup("private resource URI", [httpx.ReadTimeout("private response body")])
    timeout_error = _client_error("private request arguments", timed_out)
    assert isinstance(timeout_error, McpRequestTimeoutError)
    assert str(timeout_error) == "MCP server request timed out"
    assert timeout_error.status_code is None
    # A concrete HTTP rejection still drives the existing OAuth reauthorization path.
    mixed_error = _client_error("MCP request failed", ExceptionGroup("cleanup", [grouped_error, timed_out]))
    assert mixed_error.status_code == 401
    assert not isinstance(mixed_error, McpRequestTimeoutError)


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


@pytest.mark.protected_behavior("security-0381")
def test_mcp_rejects_unimplemented_auth_types() -> None:
    # "oauth" with a valid payload now validates.
    validate_mcp_credential_payload(auth_type="oauth", payload=_oauth_payload())

    # "contoso_auth_service" and other auth types still reject at the contract boundary.
    with pytest.raises(ValueError, match="Unsupported MCP auth type"):
        validate_mcp_credential_payload(
            auth_type="contoso_auth_service",
            payload={"headers": {"Authorization": "Bearer secret"}},
        )


@pytest.mark.protected_behavior("security-0372")
def test_mcp_oauth_payload_rejects_malformed_shapes() -> None:
    for malformed_grants in ("refresh_token", [123], [""], {"refresh_token": True}):
        with pytest.raises(ValueError, match="grant_types_supported must be a list"):
            validate_mcp_credential_payload(
                auth_type="oauth", payload=_oauth_payload(grant_types_supported=malformed_grants)
            )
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


@pytest.mark.protected_behavior("security-0371")
def test_mcp_oauth_headers_emit_bearer_and_block_needs_reauth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    try:
        server_id = str(uuid.uuid4())
        encrypted = encrypt_mcp_credential_payload(
            _oauth_payload(),
            associated_data=secret_associated_data("mcp_credential", server_id, "tenant", None, "oauth"),
        )
        active = McpCredentialRecord(
            id=str(uuid.uuid4()),
            server_id=server_id,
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
            server_id=server_id,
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


@pytest.mark.protected_behavior("security-0365")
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
    assert "archived_at IS NULL" in active_sql
    assert "archived_at IS NULL" not in deleted_sql
    assert active_params == deleted_params


@pytest.mark.protected_behavior("security-0350")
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
    assert "archived_at IS NULL" in sql
    assert params == {"server_ids": server_ids}


@pytest.mark.protected_behavior("security-0414")
async def test_mcp_visible_tool_names_are_isolated_by_user_oauth_catalog() -> None:
    oauth_server_id = str(uuid.uuid4())
    static_server_id = str(uuid.uuid4())
    tools = [
        McpTool(
            name="mcp_oauth_alpha",
            description="Alpha",
            mcp_config=_config(
                server_id=oauth_server_id,
                remote_tool_name="alpha",
                tool_digest="a" * 64,
            ),
            require_approval=False,
        ),
        McpTool(
            name="mcp_oauth_beta",
            description="Beta",
            mcp_config=_config(
                server_id=oauth_server_id,
                remote_tool_name="beta",
                tool_digest="b" * 64,
            ),
            require_approval=False,
        ),
        McpTool(
            name="mcp_static_shared",
            description="Shared",
            mcp_config=_config(
                server_id=static_server_id,
                remote_tool_name="shared",
                tool_digest="c" * 64,
            ),
            require_approval=False,
        ),
    ]

    class _Result:
        def __init__(self, rows: list[SimpleNamespace]) -> None:
            self._rows = rows

        def fetchall(self) -> list[SimpleNamespace]:
            return self._rows

    class _Session:
        def __init__(self, user_access: dict[str, str]) -> None:
            self.user_access = user_access
            self.executions: list[tuple[str, dict[str, Any]]] = []

        async def execute(self, statement, params):  # noqa: ANN001
            self.executions.append((str(statement), params))
            remote_tool_name = self.user_access[params["user_id"]]
            return _Result(
                [
                    SimpleNamespace(
                        server_id=oauth_server_id,
                        auth_type="oauth",
                        has_active_user_credential=True,
                        remote_tool_name=remote_tool_name,
                        tool_digest=("a" if remote_tool_name == "alpha" else "b") * 64,
                    ),
                    SimpleNamespace(
                        server_id=static_server_id,
                        auth_type="static_headers",
                        has_active_user_credential=False,
                        remote_tool_name=None,
                        tool_digest=None,
                    ),
                ]
            )

    session = _Session({"user-a": "alpha", "user-b": "beta"})

    visible_a = await McpService.resolve_user_visible_tool_names(
        tools,
        user_id="user-a",
        session=cast(Any, session),
    )
    visible_b = await McpService.resolve_user_visible_tool_names(
        tools,
        user_id="user-b",
        session=cast(Any, session),
    )

    assert visible_a == {"mcp_oauth_alpha", "mcp_static_shared"}
    assert visible_b == {"mcp_oauth_beta", "mcp_static_shared"}
    assert len(session.executions) == 2
    assert all("mcp_user_tool_access" in sql for sql, _params in session.executions)
    assert all("server.id = ANY(CAST(:server_ids AS uuid[]))" in sql for sql, _params in session.executions)


@pytest.mark.protected_behavior("security-0378")
async def test_mcp_oauth_tools_fail_closed_without_user_or_access_projection() -> None:
    oauth_server_id = str(uuid.uuid4())
    oauth_tool = McpTool(
        name="mcp_oauth_private",
        description="Private",
        mcp_config=_config(
            server_id=oauth_server_id,
            remote_tool_name="private",
        ),
        require_approval=False,
    )

    class _Result:
        def fetchall(self) -> list[SimpleNamespace]:
            return [
                SimpleNamespace(
                    server_id=oauth_server_id,
                    auth_type="oauth",
                    has_active_user_credential=True,
                    remote_tool_name=None,
                    tool_digest=None,
                )
            ]

    class _Session:
        async def execute(self, _statement, _params):  # noqa: ANN001
            return _Result()

    assert (
        await McpService.resolve_user_visible_tool_names([oauth_tool], user_id=None, session=cast(Any, _Session()))
        == set()
    )
    assert (
        await McpService.resolve_user_visible_tool_names(
            [oauth_tool], user_id="user-without-projection", session=cast(Any, _Session())
        )
        == set()
    )


@pytest.mark.protected_behavior("security-0364")
async def test_mcp_legacy_static_credential_adopts_an_untyped_server(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _server(auth_type="none")
    monkeypatch.setattr(
        "agentflow_core.mcp.service.encrypt_mcp_credential_payload",
        lambda _payload, **_kwargs: {"__type": "agentflow.encrypted_mcp_credentials.v1", "ciphertext": "x"},
    )

    async def _get_server(server_id: str, *, session=None):  # noqa: ANN001
        assert server_id == server.id
        return server

    class _Result:
        def __init__(self, *, rowcount: int = 0, row: Any = None) -> None:
            self.rowcount = rowcount
            self._row = row

        def fetchone(self):
            return self._row

        def scalar_one_or_none(self):
            return self._row

    credential_row = SimpleNamespace(
        tool_projection_refresh_after=None,
        id=str(uuid.uuid4()),
        server_id=server.id,
        credential_scope="tenant",
        user_id=None,
        auth_type="static_headers",
        encrypted_payload={"__type": "agentflow.encrypted_mcp_credentials.v1", "ciphertext": "x"},
        status="active",
        background_safe=False,
        refreshable=False,
    )

    class _Session:
        def __init__(self) -> None:
            self.statements: list[str] = []

        async def execute(self, statement, _params):  # noqa: ANN001
            sql = str(statement)
            self.statements.append(sql)
            if "UPDATE mcp_servers" in sql:
                return _Result(row=server.id)
            return _Result(row=credential_row)

    monkeypatch.setattr(McpService, "get_server", _get_server)
    session = _Session()

    credential = await McpService.upsert_credential(
        server_id=server.id,
        credential_scope="tenant",
        user_id=None,
        auth_type="static_headers",
        payload={"headers": {"Authorization": "Bearer secret"}},
        session=cast(Any, session),
    )

    assert credential.auth_type == "static_headers"
    assert "auth_type = 'static_headers'" in session.statements[0]
    assert "NOT EXISTS" in session.statements[0]


@pytest.mark.protected_behavior("security-0360")
async def test_mcp_delete_credential_removes_its_user_tool_projection() -> None:
    server_id = str(uuid.uuid4())
    credential_id = str(uuid.uuid4())

    class _Result:
        def scalar_one(self) -> bool:
            return True

    class _Session:
        def __init__(self) -> None:
            self.sql = ""

        async def execute(self, statement, params):  # noqa: ANN001
            self.sql = str(statement)
            assert params == {"server_id": server_id, "credential_id": credential_id}
            return _Result()

    session = _Session()
    assert await McpService.delete_credential(
        server_id=server_id,
        credential_id=credential_id,
        session=cast(Any, session),
    )
    assert "DELETE FROM mcp_user_tool_access" in session.sql
    assert "deleted_credential" in session.sql


@pytest.mark.protected_behavior("security-0380")
async def test_mcp_projection_replacement_rejects_superseded_oauth_grant() -> None:
    server_id = str(uuid.uuid4())
    stale_grant_id = str(uuid.uuid4())
    discovery = McpDiscoveryResult(
        server_name="retail_demo",
        server_version="1.0.0",
        protocol_version="2025-11-25",
        tools=[DiscoveredMcpTool("private", "Private", None, {}, None, "a" * 64)],
        catalog_digest="b" * 64,
    )

    class _Result:
        def first(self) -> None:
            return None

    class _Session:
        def __init__(self) -> None:
            self.executions = 0

        async def execute(self, statement, params):  # noqa: ANN001
            self.executions += 1
            assert "FOR UPDATE" in str(statement)
            assert params["credential_grant_id"] == stale_grant_id
            return _Result()

    session = _Session()
    with pytest.raises(McpServiceError, match="credential changed"):
        await McpService.replace_user_tool_access(
            server_id=server_id,
            user_id="bridge-user-a",
            credential_grant_id=stale_grant_id,
            discovery=discovery,
            session=cast(Any, session),
        )

    # A stale callback never reaches the DELETE/INSERT that could overwrite the
    # projection belonging to the newer active OAuth grant.
    assert session.executions == 1


@pytest.mark.protected_behavior("security-0411")
async def test_mcp_user_catalog_merge_never_marks_an_unobserved_tool_unavailable() -> None:
    existing_catalog = {
        "catalog_digest": "a" * 64,
        "protocol_version": "2025-11-25",
        "server_name": "retail_demo",
        "server_version": "1.0.0",
        "tools": [
            DiscoveredMcpTool("shared", "Shared", None, {}, None, "a" * 64).catalog_entry(),
            DiscoveredMcpTool("other_user_only", "Other", None, {}, None, "b" * 64).catalog_entry(),
        ],
    }
    server_row = SimpleNamespace(
        **vars(_server(last_catalog=existing_catalog)),
        oauth_client_secret_encrypted=None,
    )
    server = _row_to_server(server_row)
    server_id = server.id
    discovery = McpDiscoveryResult(
        server_name="retail_demo",
        server_version="1.1.0",
        protocol_version="2025-11-25",
        tools=[
            DiscoveredMcpTool("shared", "Shared", None, {"type": "object"}, None, "a" * 64),
            DiscoveredMcpTool("new_for_this_user", "New", None, {"type": "object"}, None, "c" * 64),
        ],
        catalog_digest="d" * 64,
    )
    imported_rows = [
        SimpleNamespace(
            id=str(uuid.uuid4()),
            name="mcp_retail_demo_other_user_only",
            configuration=_stored_mcp_configuration(
                server_id=server_id,
                remote_tool_name="other_user_only",
                tool_digest="b" * 64,
                catalog_status="active",
            ),
        )
    ]

    class _Result:
        def __init__(self, *, row: Any = None, rows: list[Any] | None = None) -> None:
            self._row = row
            self._rows = rows or []

        def fetchone(self):  # noqa: ANN201
            return self._row

        def fetchall(self) -> list[Any]:
            return self._rows

    class _Session:
        def __init__(self) -> None:
            self.executions: list[tuple[str, dict[str, Any]]] = []

        async def execute(self, statement, params):  # noqa: ANN001
            sql = str(statement)
            self.executions.append((sql, params))
            if "FROM mcp_servers" in sql and "FOR UPDATE" in sql:
                return _Result(row=server_row)
            if "SELECT id, name, configuration" in sql:
                return _Result(rows=imported_rows)
            return _Result()

    session = _Session()
    await McpService.merge_user_discovery_into_catalog(
        server_id,
        discovery=discovery,
        expected_server=server,
        session=cast(Any, session),
    )

    server_update = next(params for sql, params in session.executions if "UPDATE mcp_servers" in sql)
    merged_catalog = json.loads(server_update["last_catalog"])
    assert {tool["remote_tool_name"] for tool in merged_catalog["tools"]} == {
        "shared",
        "other_user_only",
        "new_for_this_user",
    }
    assert not any("UPDATE tools AS tool" in sql for sql, _params in session.executions)


@pytest.mark.protected_behavior("security-0379")
async def test_mcp_projection_refresh_candidates_are_bounded_and_filtered_in_one_query() -> None:
    server_ids = [str(uuid.uuid4()), str(uuid.uuid4())]

    class _Result:
        def fetchall(self) -> list[Any]:
            return []

    class _Session:
        def __init__(self) -> None:
            self.execution: tuple[str, dict[str, Any]] | None = None

        async def execute(self, statement, params):  # noqa: ANN001
            self.execution = (str(statement), params)
            return _Result()

    session = _Session()
    result = await McpService.list_oauth_projection_refresh_candidates(
        stale_after_seconds=900,
        limit=25,
        user_id="bridge-user-a",
        server_ids=server_ids,
        session=cast(Any, session),
    )

    assert result == []
    assert session.execution is not None
    sql, params = session.execution
    assert "tool_projection_refreshed_at" in sql
    assert "LIMIT :limit" in sql
    assert "server.id = ANY(CAST(:server_ids AS uuid[]))" in sql
    assert params["limit"] == 25
    assert params["user_id"] == "bridge-user-a"
    assert params["server_ids"] == server_ids


@pytest.mark.protected_behavior("security-0354")
@pytest.mark.parametrize("row_count", [1, 8])
async def test_mcp_catalog_status_reconciliation_uses_two_reads_one_lock_and_bulk_write(row_count: int) -> None:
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
            return _Result(rows if "SELECT id, name" in sql else None)

    session = _Session()

    await McpService.mark_imported_tools_catalog_status(
        server_id,
        catalog_status="needs_review",
        session=cast(Any, session),
    )

    assert len(session.executions) == 4
    assert sum("SELECT id, name" in sql for sql, _params in session.executions) == 2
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


@pytest.mark.protected_behavior("security-0352")
async def test_mcp_catalog_refresh_updates_contracts_and_marks_missing_tools_unavailable_in_one_bulk_write() -> None:
    server_row = SimpleNamespace(**vars(_server()), oauth_client_secret_encrypted=None)
    server = _row_to_server(server_row)
    server_id = server.id
    rows = [
        SimpleNamespace(
            id=str(uuid.uuid4()),
            name=f"mcp_retail_demo_{name}",
            assigned=False,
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
        def fetchone(self) -> SimpleNamespace:
            return server_row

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

    await McpService.update_server_catalog(
        server_id, discovery=discovery, expected_server=server, session=cast(Any, session)
    )

    assert len(session.executions) == 6
    bulk_params = next(params for sql, params in session.executions if "UPDATE tools AS tool" in sql)
    updates = json.loads(bulk_params["updates"])
    status_by_remote_name = {
        item["configuration"]["mcp"]["remote_tool_name"]: item["configuration"]["mcp"]["catalog_status"]
        for item in updates
    }
    assert status_by_remote_name == {
        "alpha": "active",
        "beta": "active",
        "gamma": "unavailable",
        "delta": "active",
    }
    alpha = next(item for item in updates if item["configuration"]["mcp"]["remote_tool_name"] == "alpha")
    assert alpha["configuration"]["mcp"]["approved_metadata"] == {"title": "Alpha", "annotations": None}
    assert all(item["configuration"]["runtime_visibility"] == {"mode": "all"} for item in updates)


@pytest.mark.protected_behavior("security-0353")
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


@pytest.mark.protected_behavior("security-0351")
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
    assert params["server_ids"] == server_ids
    assert params["user_id"] == caller_user_id
    assert params["now"] is not None


@pytest.mark.protected_behavior("security-0397")
@pytest.mark.parametrize("resource_override", [None, "https://api.example.com"])
async def test_mcp_service_update_preserves_auth_type_and_oauth_resource(
    monkeypatch: pytest.MonkeyPatch,
    resource_override: str | None,
) -> None:
    server = _server(
        auth_type="oauth",
    )

    async def _get_server(_server_id: str, *, session=None, for_update=False):  # noqa: ANN001
        return server

    class _Result:
        pass

    class _Session:
        def __init__(self) -> None:
            self.params: dict[str, Any] | None = None
            self.invalidated_server_ids: list[str] = []

        async def execute(self, statement, params):  # noqa: ANN001
            if "UPDATE mcp_servers" in str(statement):
                self.params = params
            if "SET status = 'needs_reauth'" in str(statement):
                self.invalidated_server_ids.append(params["server_id"])
            return _Result()

    monkeypatch.setattr(McpService, "get_server", _get_server)
    session = _Session()

    updated = await McpService.update_server(
        server.id, display_name="Renamed", oauth_resource=resource_override, session=cast(Any, session)
    )

    assert updated is server
    assert session.params is not None
    assert session.params["auth_type"] == "oauth"
    assert session.params["oauth_resource"] == resource_override
    assert session.invalidated_server_ids == ([server.id] if resource_override else [])


@pytest.mark.protected_behavior("security-0386")
async def test_mcp_service_import_rejects_invalid_remote_tool_name() -> None:
    with pytest.raises(McpServiceError, match="remote_tool_name must be a non-empty unpadded string"):
        await McpService.import_tool(
            server_id=str(uuid.uuid4()),
            remote_tool_name=" return_policy ",
            created_by_user_id="auth0|admin",
            session=AsyncMock(),
        )


@pytest.mark.protected_behavior("security-0396")
async def test_mcp_service_rejects_policy_hidden_generated_name_before_tool_creation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    discovered = DiscoveredMcpTool("return_policy", "Return Policy", None, {}, None, "a" * 64)
    server = _server(last_catalog={"tools": [discovered.catalog_entry()]})
    create_tool = AsyncMock()

    async def _get_server(_server_id: str, *, session=None):  # noqa: ANN001
        return server

    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(ToolService, "insert_mcp_tools_in_session", create_tool)
    snapshot = extension_contribution_registry.snapshot()
    try:
        register_catalog_exposure_policy(
            "test.catalog",
            hidden_tools={build_agentflow_tool_name(server_name=server.name, remote_tool_name="return_policy")},
        )

        with pytest.raises(McpServiceError, match="not found"):
            await McpService.import_tool(
                server_id=server.id,
                remote_tool_name="return_policy",
                created_by_user_id="auth0|admin",
                session=AsyncMock(),
            )
    finally:
        extension_contribution_registry.restore(snapshot)

    create_tool.assert_not_awaited()


@pytest.mark.protected_behavior("security-0392")
async def test_mcp_service_rejects_credentials_for_disallowed_server_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _get_server(server_id: str, *, session=None):  # noqa: ANN001
        return _server(auth_type="static_headers")

    monkeypatch.setattr(McpService, "get_server", _get_server)

    with pytest.raises(McpServiceError, match="requires a tenant-scoped static_headers credential"):
        await McpService.upsert_credential(
            server_id=str(uuid.uuid4()),
            credential_scope="user",
            user_id="auth0|user",
            auth_type="static_headers",
            payload={"headers": {"Authorization": "Bearer secret"}},
        )


@pytest.mark.protected_behavior("security-0398")
async def test_mcp_service_upsert_credential_uses_atomic_conflict_update(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _server(auth_type="static_headers")
    monkeypatch.setattr(
        "agentflow_core.mcp.service.encrypt_mcp_credential_payload",
        lambda _payload, **_kwargs: {"__type": "agentflow.encrypted_mcp_credentials.v1", "ciphertext": "x"},
    )

    async def _get_server(server_id: str, *, session=None):  # noqa: ANN001
        assert server_id == server.id
        return server

    class _Result:
        def fetchone(self):
            return SimpleNamespace(
                tool_projection_refresh_after=None,
                id=str(uuid.uuid4()),
                server_id=server.id,
                credential_scope="tenant",
                user_id=None,
                auth_type="static_headers",
                encrypted_payload={"__type": "agentflow.encrypted_mcp_credentials.v1", "ciphertext": "x"},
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
        auth_type="static_headers",
        payload={"headers": {"Authorization": "Bearer secret"}},
        session=cast(Any, session),
    )

    assert credential.credential_scope == "tenant"
    assert len(session.statements) == 1
    assert "ON CONFLICT (server_id, credential_scope, (COALESCE(user_id, ''))) DO UPDATE" in session.statements[0]
    assert "DELETE FROM mcp_credentials" not in session.statements[0]


@pytest.mark.protected_behavior("security-0394")
async def test_mcp_service_rejects_padded_runtime_user_id() -> None:
    with pytest.raises(McpServiceError, match="non-empty unpadded user_id"):
        await McpService.get_runtime_credential(
            server_id=str(uuid.uuid4()),
            credential_scope="user",
            user_id=" auth0|user ",
        )


@pytest.mark.protected_behavior("security-0395")
async def test_mcp_service_rejects_padded_user_credential_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _get_server(server_id: str, *, session=None):  # noqa: ANN001
        return _server()

    monkeypatch.setattr(McpService, "get_server", _get_server)

    with pytest.raises(McpServiceError, match="non-empty unpadded user_id"):
        await McpService.upsert_credential(
            server_id=str(uuid.uuid4()),
            credential_scope="user",
            user_id=" auth0|user ",
            auth_type="none",
            payload=None,
        )


@pytest.mark.protected_behavior("security-0393")
async def test_mcp_service_rejects_non_boolean_background_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _get_server(server_id: str, *, session=None):  # noqa: ANN001
        return _server(auth_type="static_headers")

    monkeypatch.setattr(McpService, "get_server", _get_server)

    with pytest.raises(McpServiceError, match="background_safe must be a boolean"):
        await McpService.upsert_credential(
            server_id=str(uuid.uuid4()),
            credential_scope="tenant",
            user_id=None,
            auth_type="static_headers",
            payload={"headers": {"Authorization": "Bearer secret"}},
            background_safe="true",  # type: ignore[arg-type]
        )


@pytest.mark.protected_behavior("security-0390")
async def test_mcp_service_import_requires_discovered_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _get_server(server_id: str, *, session=None):  # noqa: ANN001
        return _server(last_catalog=None)

    monkeypatch.setattr(McpService, "get_server", _get_server)

    with pytest.raises(McpServiceError, match="Discover the MCP server catalog"):
        await McpService.import_tool(
            server_id=str(uuid.uuid4()),
            remote_tool_name="return_policy",
            created_by_user_id="auth0|admin",
            session=AsyncMock(),
        )


@pytest.mark.protected_behavior("security-0387")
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
        return _server(last_catalog=catalog)

    monkeypatch.setattr(McpService, "get_server", _get_server)

    with pytest.raises(McpServiceError, match="missing required fields"):
        await McpService.import_tool(
            server_id=str(uuid.uuid4()),
            remote_tool_name="return_policy",
            created_by_user_id="auth0|admin",
            session=AsyncMock(),
        )


@pytest.mark.protected_behavior("security-0391")
async def test_mcp_service_import_rejects_invalid_stored_tool_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    catalog = {
        "tools": [
            {
                "description": "Return policy",
                "input_schema": {"type": "string"},
                "output_schema": None,
                "remote_tool_name": "return_policy",
                "title": "Return policy",
                "tool_digest": "c" * 64,
            }
        ]
    }

    async def _get_server(server_id: str, *, session=None):  # noqa: ANN001
        return _server(last_catalog=catalog)

    monkeypatch.setattr(McpService, "get_server", _get_server)

    with pytest.raises(McpServiceError, match="input_schema.type must be 'object'"):
        await McpService.import_tool(
            server_id=str(uuid.uuid4()),
            remote_tool_name="return_policy",
            created_by_user_id="auth0|admin",
            session=AsyncMock(),
        )


# --------------------------------------------------------------------------- #
# oauth runtime: pre-call refresh + 401/403 handling
# --------------------------------------------------------------------------- #


def _oauth_credential(
    server_id: str, *, expires_in_seconds: int, refreshable: bool = True, status: str = "active"
) -> McpCredentialRecord:
    from datetime import timedelta

    from agentflow_core.utils.datetime_utils import utc_now_aware

    expiry = utc_now_aware() + timedelta(seconds=expires_in_seconds)
    payload = {
        "tokens": {
            "access_token": "access-token-value",
            "token_type": "Bearer",
            "refresh_token": "refresh-token-value",
            "expires_at": expiry.replace(microsecond=0).isoformat(),
        },
        "client_info": {"client_id": "client-abc", "redirect_uris": ["https://app.example.com/cb"]},
        "authorization_server": "https://auth.test/",
        "resource": "https://mcpdemo.tools/mcp",
        "token_endpoint": "https://auth.test/token",
    }
    return McpCredentialRecord(
        id=str(uuid.uuid4()),
        server_id=server_id,
        credential_scope="user",
        user_id="bridge-principal-id",
        auth_type="oauth",
        encrypted_payload=encrypt_mcp_credential_payload(
            payload,
            associated_data=secret_associated_data("mcp_credential", server_id, "user", "bridge-principal-id", "oauth"),
        ),
        status=status,
        background_safe=True,
        refreshable=refreshable,
        token_expires_at=expiry,
        oauth_grant_id=str(uuid.uuid4()),
    )


class _RaisingMcpClient:
    def __init__(self, error: McpClientError) -> None:
        self.error = error
        self.calls = 0

    async def call_tool(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        raise self.error


@pytest.mark.protected_behavior("security-0373")
async def test_mcp_oauth_pre_call_refresh_for_expiring_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    try:
        from agentflow_core.models.executable import ExecutionContext
        from agentflow_core.tools import mcp_runtime as runtime_module

        result = {"content": [], "structuredContent": None, "isError": False}
        fake_client = _FakeMcpClient(result)
        server = _server(auth_type="oauth")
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
        monkeypatch.setattr(
            McpService,
            "user_tool_access_snapshot",
            lambda **_kwargs: asyncio.sleep(0, result=frozenset({("return_policy", "a" * 64)})),
        )
        monkeypatch.setattr(runtime_module, "refresh_oauth_credential", _refresh)

        tool = McpTool(
            name="mcp_retail_demo_return_policy",
            description="Return policy",
            mcp_config=_config(server_id=server.id),
            require_approval=False,
            client=fake_client,
        )
        context = ExecutionContext(call_id="mcp_call_oauth", tenant_id="agentflow")

        out = await (
            await tool._execute_with_retry(
                {},
                context,
                runtime=build_tool_runtime_context(
                    call_id="mcp_call_oauth",
                    tenant_id="agentflow",
                    user_id="bridge-principal-id",
                    request_context=RuntimeContext(memory_enabled=True, interactive_client=True),
                ),
                call_timeout=tool.timeout,
            )
        ).collect()

        assert out == {"type": "mcp_tool_result", "result": result, "content_trust": "untrusted_external"}
        assert refresh_calls == ["runtime_pre_call"]
        # Headers were built from the REFRESHED record's access token.
        assert fake_client.calls[0]["headers"] == {"Authorization": "Bearer access-token-value"}
    finally:
        get_encryption_service.cache_clear()


@pytest.mark.protected_behavior("security-0375")
async def test_mcp_oauth_runtime_rejects_tool_outside_current_user_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    try:
        server = _server(auth_type="oauth")
        credential = _oauth_credential(server.id, expires_in_seconds=3600)
        fake_client = _FakeMcpClient({"content": [], "structuredContent": None, "isError": False})

        monkeypatch.setattr(McpService, "get_server", lambda *_args, **_kwargs: asyncio.sleep(0, result=server))
        monkeypatch.setattr(
            McpService,
            "get_runtime_credential",
            lambda **_kwargs: asyncio.sleep(0, result=credential),
        )
        monkeypatch.setattr(
            McpService,
            "user_tool_access_snapshot",
            lambda **_kwargs: asyncio.sleep(0, result=frozenset()),
        )
        tool = McpTool(
            name="mcp_retail_demo_return_policy",
            description="Return policy",
            mcp_config=_config(server_id=server.id),
            require_approval=False,
            client=fake_client,
        )

        with pytest.raises(ToolExecutionError) as exc_info:
            await (
                await tool._execute_with_retry(
                    {},
                    ExecutionContext(call_id="mcp_user_projection", tenant_id="agentflow"),
                    runtime=build_tool_runtime_context(
                        call_id="mcp_user_projection",
                        tenant_id="agentflow",
                        user_id="bridge-user-a",
                        request_context=RuntimeContext(memory_enabled=True, interactive_client=True),
                    ),
                    call_timeout=tool.timeout,
                )
            ).collect()

        assert exc_info.value.error_type == "MCP_TOOL_NOT_AVAILABLE"
        assert exc_info.value.details["reason"] == "tool_not_available"
        assert fake_client.calls == []
    finally:
        get_encryption_service.cache_clear()


@pytest.mark.protected_behavior("security-0368")
async def test_mcp_oauth_401_flips_needs_reauth_and_maps_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    try:
        from agentflow_core.models.executable import ExecutionContext

        server = _server(auth_type="oauth")
        credential = _oauth_credential(server.id, expires_in_seconds=3600, refreshable=False)
        flipped: list[str] = []

        async def _get_server(server_id: str, *, session=None):  # noqa: ANN001
            return server

        async def _get_runtime_credential(**_kwargs: Any) -> McpCredentialRecord:
            return credential

        async def _set_needs_reauth(  # noqa: ANN001
            *, server_id, credential_id, oauth_grant_id, session=None
        ):
            assert oauth_grant_id == credential.oauth_grant_id
            flipped.append(credential_id)
            return True

        monkeypatch.setattr(McpService, "get_server", _get_server)
        monkeypatch.setattr(McpService, "get_runtime_credential", _get_runtime_credential)
        monkeypatch.setattr(
            McpService,
            "user_tool_access_snapshot",
            lambda **_kwargs: asyncio.sleep(0, result=frozenset({("return_policy", "a" * 64)})),
        )
        monkeypatch.setattr(McpService, "set_oauth_grant_needs_reauth", staticmethod(_set_needs_reauth))

        tool = McpTool(
            name="mcp_retail_demo_return_policy",
            description="Return policy",
            mcp_config=_config(server_id=server.id),
            require_approval=False,
            client=_RaisingMcpClient(McpClientError("rejected", status_code=401)),
        )
        context = ExecutionContext(call_id="mcp_call_401", tenant_id="agentflow")

        with pytest.raises(ToolExecutionError) as exc_info:
            await (
                await tool._execute_with_retry(
                    {},
                    context,
                    runtime=build_tool_runtime_context(
                        call_id="mcp_call_401",
                        tenant_id="agentflow",
                        user_id="bridge-principal-id",
                        request_context=RuntimeContext(memory_enabled=True, interactive_client=True),
                    ),
                    call_timeout=tool.timeout,
                )
            ).collect()

        assert exc_info.value.error_type == "MCP_REAUTH_REQUIRED"
        assert "re-authorize" in exc_info.value.message
        assert exc_info.value.details["credential_scope"] == "user"
        assert flipped == [credential.id]
    finally:
        get_encryption_service.cache_clear()


@pytest.mark.protected_behavior("security-0370")
async def test_mcp_oauth_already_needs_reauth_maps_error_without_remote_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    try:
        from agentflow_core.models.executable import ExecutionContext

        server = _server(auth_type="oauth")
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
            await (
                await tool._execute_with_retry(
                    {},
                    context,
                    runtime=build_tool_runtime_context(
                        call_id="mcp_call_dead_grant",
                        tenant_id="agentflow",
                        user_id="bridge-principal-id",
                        request_context=RuntimeContext(memory_enabled=True, interactive_client=True),
                    ),
                    call_timeout=tool.timeout,
                )
            ).collect()

        assert exc_info.value.error_type == "MCP_REAUTH_REQUIRED"
        assert "re-authorize" in exc_info.value.message
        assert exc_info.value.details["credential_scope"] == "user"
        assert client.calls == 0
    finally:
        get_encryption_service.cache_clear()


@pytest.mark.protected_behavior("security-0369")
async def test_mcp_oauth_403_does_not_flip_status(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    try:
        from agentflow_core.models.executable import ExecutionContext

        server = _server(auth_type="oauth")
        credential = _oauth_credential(server.id, expires_in_seconds=3600)
        flipped: list[str] = []

        async def _get_server(server_id: str, *, session=None):  # noqa: ANN001
            return server

        async def _get_runtime_credential(**_kwargs: Any) -> McpCredentialRecord:
            return credential

        async def _set_needs_reauth(*, credential_id, **_kwargs: Any) -> bool:
            flipped.append(credential_id)  # pragma: no cover - must not fire for 403
            return True

        monkeypatch.setattr(McpService, "get_server", _get_server)
        monkeypatch.setattr(McpService, "get_runtime_credential", _get_runtime_credential)
        monkeypatch.setattr(
            McpService,
            "user_tool_access_snapshot",
            lambda **_kwargs: asyncio.sleep(0, result=frozenset({("return_policy", "a" * 64)})),
        )
        monkeypatch.setattr(McpService, "set_oauth_grant_needs_reauth", staticmethod(_set_needs_reauth))

        tool = McpTool(
            name="mcp_retail_demo_return_policy",
            description="Return policy",
            mcp_config=_config(server_id=server.id),
            require_approval=False,
            client=_RaisingMcpClient(McpClientError("forbidden", status_code=403)),
        )
        context = ExecutionContext(call_id="mcp_call_403", tenant_id="agentflow")

        with pytest.raises(ToolExecutionError) as exc_info:
            await (
                await tool._execute_with_retry(
                    {},
                    context,
                    runtime=build_tool_runtime_context(
                        call_id="mcp_call_403",
                        tenant_id="agentflow",
                        user_id="bridge-principal-id",
                        request_context=RuntimeContext(memory_enabled=True, interactive_client=True),
                    ),
                    call_timeout=tool.timeout,
                )
            ).collect()

        # 403 is a permission decision: generic error, status untouched.
        assert exc_info.value.error_type == "MCP_EXECUTION_ERROR"
        assert flipped == []
    finally:
        get_encryption_service.cache_clear()


async def test_mcp_call_deadline_can_extend_the_configured_default_without_an_inner_timeout(monkeypatch):
    server = _server()
    monkeypatch.setattr(McpService, "get_server", lambda *_a, **_k: asyncio.sleep(0, result=server))

    class DelayedClient(_FakeMcpClient):
        async def call_tool(self, *args, **kwargs):
            await asyncio.sleep(0.02)
            return await super().call_tool(*args, **kwargs)

    client = DelayedClient({"content": [], "structuredContent": None, "isError": False})
    tool = McpTool(
        name="mcp_deadline",
        description="Deadline",
        mcp_config=_config(),
        require_approval=False,
        execution_timeout=0.001,
        client=client,
    )
    result = await tool._execute_call(
        {},
        ExecutionContext(call_id="extended-deadline"),
        build_tool_runtime_context(call_id="extended-deadline", tenant_id="tenant-a"),
        call_timeout=1,
        progress_callback=AsyncMock(),
    )
    assert result["type"] == "mcp_tool_result"
    assert len(client.calls) == 1


@pytest.mark.parametrize("phase", ["server_lookup", "credential_lookup", "request"])
async def test_mcp_call_deadline_covers_lookup_auth_and_transport_with_one_timeout_contract(monkeypatch, phase):
    entered = asyncio.Event()
    server = _server(auth_type="static_headers" if phase == "credential_lookup" else "none")

    async def blocked(*_args, **_kwargs):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(
        McpService,
        "get_server",
        blocked if phase == "server_lookup" else lambda *_a, **_k: asyncio.sleep(0, result=server),
    )
    monkeypatch.setattr(McpService, "get_runtime_credential", blocked)
    client = _FakeMcpClient({})
    monkeypatch.setattr(client, "call_tool", blocked)
    tool = McpTool(
        name="mcp_deadline", description="Deadline", mcp_config=_config(), require_approval=False, client=client
    )
    with pytest.raises(ToolExecutionError) as rejected:
        await tool._execute_call(
            {},
            ExecutionContext(call_id="bounded-deadline"),
            build_tool_runtime_context(call_id="bounded-deadline", tenant_id="tenant-a"),
            call_timeout=0.01,
            progress_callback=AsyncMock(),
        )
    assert entered.is_set()
    assert rejected.value.error_type == "MCP_TIMEOUT"
    assert rejected.value.message == "MCP server request timed out"


async def test_direct_mcp_tool_request_owns_a_deadline_around_server_lookup(monkeypatch):
    async def blocked(*_args, **_kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(McpService, "get_server", blocked)
    tool = McpTool(name="mcp_deadline", description="Deadline", mcp_config=_config(), require_approval=False)
    callback = AsyncMock()
    with pytest.raises(McpRequestTimeoutError, match="MCP server request timed out"):
        await tool.request_server(
            callback, runtime=build_tool_runtime_context(call_id="direct-deadline"), execution_timeout=0.01
        )
    callback.assert_not_awaited()


async def test_direct_mcp_server_request_deadline_includes_credential_resolution(monkeypatch):
    from agentflow_core.tools.mcp_runtime import McpServerRequestError, request_mcp_server

    async def blocked(**_kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(McpService, "get_runtime_credential", blocked)
    callback = AsyncMock()
    with pytest.raises(McpServerRequestError) as rejected:
        await request_mcp_server(
            callback,
            server=_server(auth_type="static_headers"),
            runtime=build_tool_runtime_context(call_id="resource-deadline"),
            execution_timeout=0.01,
        )
    assert isinstance(rejected.value.error, McpRequestTimeoutError)
    assert str(rejected.value.error) == "MCP server request timed out"
    callback.assert_not_awaited()
