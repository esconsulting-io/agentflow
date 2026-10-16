import asyncio
from dataclasses import replace

import pytest

from framework.decorators import tool
from framework.exceptions import MalformedSchemaError, ToolValidationError
from framework.models.executable import EventType
from framework.services.tool_service import (
    ToolData,
    _encrypt_tool_credentials,
    tool_runtime_from_data,
)
from framework.tools import tool as tool_module
from framework.tools.integration_dependencies import ToolIntegrationDependency
from framework.tools.runtime_context import ToolRuntimeContext, build_tool_runtime_context
from framework.tools.tool import MAX_TOOL_EVENT_CONTENT_CHARS, Tool, _bounded_tool_result_to_jsonable
from framework.utils.encryption import get_encryption_service

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_runtime_tool_failure_preserves_the_error_without_serializing_injected_context():
    """A dependency failure must remain useful even when runtime capabilities cannot be copied."""
    blocker = asyncio.Event()
    waiter = asyncio.create_task(blocker.wait())
    await asyncio.sleep(0)

    @tool(name="runtime_failure_diagnostic", description="Fail at an external dependency")
    async def fail_dependency(query: str, *, runtime: ToolRuntimeContext) -> None:
        assert runtime.cancellation_token is blocker
        raise ValueError("Owned dependency is unavailable")

    try:
        base = build_tool_runtime_context(call_id="runtime-failure", cancellation_token=blocker)
        runtime = replace(base, client=replace(base.client, interactive=False))
        events = [
            event
            async for event in fail_dependency.get().run(
                input={"query": "synthetic task"}, runtime=runtime, cancellation_token=blocker, stream=False
            )
        ]
        [error] = [event for event in events if event.type == EventType.ERROR]
        assert error.content["error_type"] == "EXECUTION_ERROR"
        assert error.content["error_message"] == "Owned dependency is unavailable"
        assert error.content["retryable"] is False
    finally:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)


@pytest.mark.asyncio
async def test_framework_injected_tool_kwargs_are_hidden_from_public_schema_but_supplied_at_runtime():
    seen: dict[str, str | None] = {}

    def needs_runtime_call_id(query: str, call_id: str) -> dict[str, str | None]:
        seen["query"] = query
        seen["call_id"] = call_id
        return {"call_id": call_id}

    tool = Tool(name="needs_runtime_call_id", description="Runtime kwarg probe", func=needs_runtime_call_id)

    schema = tool.input_schema_openai
    assert "query" in schema["properties"]
    assert "call_id" not in schema["properties"]
    assert schema["required"] == ["query"]

    events = [
        event
        async for event in tool.run(
            runtime=build_tool_runtime_context(call_id="tool_runtime_1", conversation_id="conv_runtime"),
            input={"query": "hello"},
            call_id="tool_runtime_1",
            conversation_id="conv_runtime",
            stream=False,
        )
    ]

    assert seen == {"query": "hello", "call_id": "tool_runtime_1"}
    assert events[-1].type == EventType.END
    assert events[-1].content["result"] == {"call_id": "tool_runtime_1"}


def test_domain_specific_conversation_filter_remains_public_tool_parameter():
    def filters_by_conversation(target_conversation_id: str, query: str = "") -> dict[str, str]:
        return {"target_conversation_id": target_conversation_id, "query": query}

    tool = Tool(
        name="filters_by_conversation",
        description="Business argument probe",
        func=filters_by_conversation,
    )

    schema = tool.input_schema_openai
    assert "target_conversation_id" in schema["properties"]
    assert "query" in schema["properties"]
    assert schema["required"] == ["target_conversation_id"]


def test_persisted_tool_runtime_restores_credentials_without_exposing_secret(monkeypatch):
    # ``_decrypt_tool_credentials`` fails loud on unencrypted credentials, so
    # the fixture must round-trip through the production encryption helper
    # rather than embedding plaintext in the persisted row.
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    try:
        encrypted_credentials = _encrypt_tool_credentials({"token": "secret-token"})
        data = ToolData(
            id="tool-runtime-credentials",
            name="persisted_credential_tool",
            description="Persisted credential probe",
            function_code="def persisted_credential_tool() -> dict:\n    return {'ok': True}\n",
            configuration={
                "secure_execution": False,
                "credentials": encrypted_credentials,
                "client_dependencies": ["example_crm"],
            },
        )

        tool = tool_runtime_from_data(data)

        assert tool.credentials == {"token": "secret-token"}
        assert tool.client_dependencies == ("example_crm",)
        assert tool.to_dict()["has_credentials"] is True
        assert "credentials" not in tool.to_dict()
    finally:
        get_encryption_service.cache_clear()


def test_persisted_tool_runtime_restores_integration_dependencies() -> None:
    data = ToolData(
        id="tool-runtime-integration-dependencies",
        name="persisted_integration_tool",
        description="Persisted integration dependency probe",
        function_code="def persisted_integration_tool() -> dict:\n    return {'ok': True}\n",
        configuration={
            "secure_execution": False,
            "integration_dependencies": [
                {"provider_id": "perplexity", "capability": "web_search"},
            ],
        },
    )

    tool = tool_runtime_from_data(data)

    assert tool.integration_dependencies == (
        ToolIntegrationDependency(provider_id="perplexity", capability="web_search"),
    )
    assert tool.to_dict()["integration_dependencies"] == [
        {
            "provider_id": "perplexity",
            "required": True,
            "visibility": "catalog",
            "capability": "web_search",
        }
    ]


def test_persisted_tool_runtime_rejects_malformed_integration_dependency() -> None:
    data = ToolData(
        id="tool-runtime-invalid-integration-dependencies",
        name="persisted_invalid_integration_tool",
        description="Persisted integration dependency probe",
        function_code="def persisted_invalid_integration_tool() -> dict:\n    return {'ok': True}\n",
        configuration={
            "secure_execution": False,
            "integration_dependencies": [{"provider_id": "not/a/provider"}],
        },
    )

    with pytest.raises(ValueError, match="Unsupported integration dependency provider_id"):
        tool_runtime_from_data(data)


def test_persisted_tool_runtime_restores_sandbox_mode(monkeypatch):
    captured: dict[str, object] = {}

    class FakeDenoSandboxExecutor:
        def __init__(self, timeout: float = 10.0) -> None:
            captured["timeout"] = timeout

    monkeypatch.setattr("framework.tools.sandbox.deno_executor.DenoSandboxExecutor", FakeDenoSandboxExecutor)

    data = ToolData(
        id="tool-runtime-sandbox",
        name="persisted_sandbox_tool",
        description="Persisted sandbox mode probe",
        function_code="",
        configuration={
            "secure_execution": True,
            "sandbox_mode": "deno",
            "execution_timeout": 7.0,
            "export_name": "persisted_sandbox_tool",
        },
        source="toolkit",
        metadata={"module_name": "acme-tools", "version": 3},
    )

    tool = tool_runtime_from_data(data)

    assert tool.sandbox_mode == "deno"
    assert tool.source == "toolkit"
    assert tool.persistent_metadata == {"module_name": "acme-tools", "version": 3}
    assert captured == {"timeout": 7.0}


def test_persisted_function_code_tool_validates_provided_args_schema():
    tool = tool_runtime_from_data(
        ToolData(
            id="tool-runtime-schema",
            name="customer_echo",
            description="Customer echo probe",
            function_code="def customer_echo(value: str) -> dict:\n    return {'value': value}\n",
            configuration={
                "secure_execution": False,
                "args_schema": {
                    "type": "object",
                    "properties": {"value": {"type": "string"}},
                    "required": ["value"],
                },
            },
        )
    )

    assert tool._parse_and_validate_input({"value": "hello"}) == {"value": "hello"}

    with pytest.raises(ToolValidationError, match="Missing required parameter 'value'"):
        tool._parse_and_validate_input({})


def test_persisted_function_code_tool_preserves_primitive_union_validation() -> None:
    tool = tool_runtime_from_data(
        ToolData(
            id="tool-runtime-union-schema",
            name="customer_union_echo",
            description="Customer union validation probe",
            function_code="def customer_union_echo(value):\n    return {'value': value}\n",
            configuration={
                "secure_execution": False,
                "args_schema": {
                    "type": "object",
                    "properties": {
                        "value": {
                            "anyOf": [
                                {"type": "string"},
                                {"type": "integer"},
                                {"type": "null"},
                            ]
                        }
                    },
                    "required": ["value"],
                },
            },
        )
    )

    assert tool._parse_and_validate_input({"value": "renewals"}) == {"value": "renewals"}
    assert tool._parse_and_validate_input({"value": 7}) == {"value": 7}
    assert tool._parse_and_validate_input({"value": None}) == {"value": None}
    assert {branch.get("type") for branch in tool.input_schema_openai["properties"]["value"]["anyOf"]} == {
        "string",
        "integer",
        "null",
    }

    with pytest.raises(ToolValidationError, match="valid string.*valid integer"):
        tool._parse_and_validate_input({"value": []})
    with pytest.raises(ToolValidationError):
        tool._parse_and_validate_input({"value": True})


@pytest.mark.parametrize(
    "unsupported_branch",
    [
        {"type": "array", "items": {"type": "unsupported"}},
        {"type": "object", "additionalProperties": {"type": "unsupported"}},
    ],
)
def test_persisted_function_code_tool_rejects_nested_unsupported_union_schema(
    unsupported_branch: dict[str, object],
) -> None:
    with pytest.raises(MalformedSchemaError, match="is not supported: 'unsupported'"):
        tool_runtime_from_data(
            ToolData(
                id="tool-runtime-invalid-nested-union-schema",
                name="customer_invalid_union_echo",
                description="Invalid nested union validation probe",
                function_code="def customer_invalid_union_echo(value):\n    return {'value': value}\n",
                configuration={
                    "secure_execution": False,
                    "args_schema": {
                        "type": "object",
                        "properties": {
                            "value": {
                                "anyOf": [
                                    unsupported_branch,
                                    {"type": "string"},
                                ]
                            }
                        },
                        "required": ["value"],
                    },
                },
            )
        )


def test_framework_agents_public_import_exports_subagent():
    from framework.agents import Agent, SubAgent

    assert Agent.__name__ == "Agent"
    assert SubAgent.__name__ == "SubAgent"


@pytest.mark.parametrize(
    "delta",
    [
        "hello world",
        "a short streamed token delta",
        "x" * 1000,
        42,
        3.14,
        True,
        None,
    ],
)
def test_bounded_jsonable_short_delta_skips_full_json_dumps(monkeypatch, delta):
    """Streaming-sized scalars/strings must not pay a full ``json.dumps`` encode.

    The cap check used to ``json.dumps``-encode every delta just to measure it.
    A delta that cannot approach the cap takes the fast path, so ``json.dumps``
    is never reached for it.
    """

    def exploding_json_dumps(*_args, **_kwargs):
        raise AssertionError("json.dumps must not be invoked for sub-cap deltas")

    monkeypatch.setattr(tool_module.json, "dumps", exploding_json_dumps)

    assert _bounded_tool_result_to_jsonable(delta) == delta


def test_bounded_jsonable_oversized_string_is_still_capped():
    """Genuinely oversized content is truncated exactly as before the fast path."""
    oversized = "z" * (MAX_TOOL_EVENT_CONTENT_CHARS + 25)

    bounded = _bounded_tool_result_to_jsonable(oversized)

    assert isinstance(bounded, dict)
    assert bounded["truncated"] is True
    assert bounded["original_type"] == "str"
    assert len(bounded["preview"]) == MAX_TOOL_EVENT_CONTENT_CHARS
    # Compact JSON adds the two surrounding quotes to the raw length.
    assert bounded["omitted_chars"] == (len(oversized) + 2) - MAX_TOOL_EVENT_CONTENT_CHARS


def test_bounded_jsonable_oversized_container_is_still_capped():
    """A large non-scalar payload bypasses the fast path and is truncated."""
    oversized = {"chunk": "q" * (MAX_TOOL_EVENT_CONTENT_CHARS + 10)}

    bounded = _bounded_tool_result_to_jsonable(oversized)

    assert isinstance(bounded, dict)
    assert bounded["truncated"] is True
    assert bounded["original_type"] == "dict"
    assert len(bounded["preview"]) == MAX_TOOL_EVENT_CONTENT_CHARS
    assert bounded["omitted_chars"] > 0


def test_bounded_jsonable_small_container_still_serialized():
    """Small containers stay on the full path but pass through unchanged."""
    payload = {"a": 1, "b": ["x", "y"], "c": None}

    assert _bounded_tool_result_to_jsonable(payload) == payload
