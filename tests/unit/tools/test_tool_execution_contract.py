import asyncio
import contextvars
from datetime import datetime, timedelta, timezone
import json
import threading
import time
from typing import Annotated
import uuid
import warnings

from jsonschema import ValidationError as JsonSchemaValidationError, validate
from pydantic import Field, create_model as create_pydantic_model
import pytest

from framework.context.tool_context import clear_context, ensure_request_cache
from framework.decorators.tool import extract_param_descriptions
from framework.exceptions import MalformedSchemaError, ToolExecutionError, ToolValidationError
from framework.execution.runtime_context import RuntimeContext
from framework.models.executable import Event, EventType, ExecutionContext
from framework.registry import tool_registry
from framework.services.execution_contract import (
    TERMINAL_OUTCOME_QUESTION_ANSWERED,
    TERMINAL_OUTCOME_QUESTION_TIMEOUT,
    TERMINAL_OUTCOME_USER_STOPPED,
)
from framework.tools import result_summarizers
from framework.tools.clean_validation import (
    _inline_local_refs,
    create_model_from_openai_schema,
    create_model_from_signature,
    get_parameter_schema_clean,
    parse_tool_input_to_args,
)
from framework.tools.discovery import import_tool_modules
from framework.tools.result_cache import CachedResultRef
from framework.tools.result_summarizers import cache_large_result, register_cached_tool
from framework.tools.runtime_context import build_tool_runtime_context
from framework.tools.tool import Tool
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture


def _placeholder_schema_paths(value: object, path: str) -> list[str]:
    if isinstance(value, str):
        return [f"{path}: {value}"] if "Parameter " in value else []
    if isinstance(value, dict):
        paths: list[str] = []
        for key, item in value.items():
            paths.extend(_placeholder_schema_paths(item, f"{path}.{key}"))
        return paths
    if isinstance(value, list):
        paths = []
        for index, item in enumerate(value):
            paths.extend(_placeholder_schema_paths(item, f"{path}[{index}]"))
        return paths
    return []


@pytest.mark.asyncio
async def test_openai_schema_dict_is_converted_and_validated():
    schema = {
        "type": "object",
        "properties": {
            "x": {"type": "integer", "description": "first"},
            "y": {"type": "string", "description": "second"},
        },
        "required": ["x"],
    }

    def echo_x(x: int, y: str | None = None) -> dict:
        return {"x": x, "y": y}

    tool = Tool(
        name=f"echo_x_{uuid.uuid4().hex}",
        description="echo x",
        func=echo_x,
        args_schema=schema,
    )

    events = []
    async for event in tool.run(
        runtime=build_tool_runtime_context(call_id="test_tool_run_80"),
        input=json.dumps({"y": "hi"}),
        stream=False,
        verbose=False,
    ):
        events.append(event)

    # Should error on missing required 'x'
    assert any(e.type == EventType.ERROR for e in events)
    err = next(e for e in events if e.type == EventType.ERROR)
    assert isinstance(err.content, dict)
    assert err.content.get("error_type") == "ToolValidationError"
    assert isinstance(err.content.get("error_info"), dict)


@pytest.mark.asyncio
async def test_openai_schema_rejects_extra_arguments():
    schema = {
        "type": "object",
        "properties": {"x": {"type": "integer"}},
        "required": ["x"],
    }

    def echo_x(x: int) -> int:
        return x

    tool = Tool(name=f"strict_{uuid.uuid4().hex}", description="strict", func=echo_x, args_schema=schema)
    events = []
    async for event in tool.run(
        runtime=build_tool_runtime_context(call_id="test_tool_run_104"),
        input={"x": 1, "typo": True},
        stream=False,
        verbose=False,
    ):
        events.append(event)

    err = next(e for e in events if e.type == EventType.ERROR)
    assert isinstance(err.content, dict)
    assert err.content.get("error_type") == "ToolValidationError"
    assert isinstance(err.content.get("error_info"), dict)
    # ``error_message`` lives once at the event's top level; ``error_info`` is the
    # structured home for tool identity/inputs.
    assert "Unknown parameter 'typo'" in err.content["error_message"]
    assert "x" in err.content["error_message"]


def test_openai_schema_optional_containers_default_to_empty_values():
    schema = {
        "type": "object",
        "properties": {
            "filters": {"type": "array", "items": {"type": "string"}},
            "options": {"type": "object"},
            "note": {"type": "string"},
        },
        "required": [],
    }

    model = create_model_from_openai_schema(schema, model_name="OptionalContainers")
    assert model is not None

    validated = model.model_validate({})

    assert validated.filters == []
    assert validated.options == {}
    assert validated.note is None


@pytest.mark.parametrize(
    ("required", "match"),
    [
        ("filters", "must be a list"),
        (["filters", "filters"], "must be unique"),
        (["missing"], "unknown parameter"),
        ([""], "non-empty strings"),
    ],
)
def test_openai_schema_rejects_malformed_required_metadata(required, match):
    schema = {
        "type": "object",
        "properties": {"filters": {"type": "array", "items": {"type": "string"}}},
        "required": required,
    }

    with pytest.raises(MalformedSchemaError, match=match):
        create_model_from_openai_schema(schema, model_name="MalformedRequired")


def test_openai_schema_without_descriptions_does_not_emit_parameter_placeholders():
    schema = {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
    }

    model = create_model_from_openai_schema(schema, model_name="UndescribedOpenAISchema")
    assert model is not None

    properties = model.model_json_schema()["properties"]
    assert "description" not in properties["query"]
    assert _placeholder_schema_paths(properties, "UndescribedOpenAISchema.properties") == []


def test_signature_schema_prefers_docstring_then_annotated_descriptions():
    RichText = Annotated[
        str,
        Field(min_length=1, description="Annotated description should be used only when docstring is silent."),
    ]
    RichCount = Annotated[int, Field(ge=1, description="Annotated count description survives without docstring.")]

    def schema_source(docstring_value: RichText, annotated_value: RichCount, bare_value: str) -> None:
        """Exercise parameter description precedence.

        Args:
            docstring_value: Docstring description wins.
        """

    model = create_model_from_signature(
        schema_source,
        "schema_source",
        param_descriptions=extract_param_descriptions(schema_source.__doc__ or ""),
    )
    assert model is not None

    properties = model.model_json_schema()["properties"]
    assert properties["docstring_value"]["description"] == "Docstring description wins."
    assert properties["annotated_value"]["description"] == "Annotated count description survives without docstring."
    assert "description" not in properties["bare_value"]
    assert _placeholder_schema_paths(properties, "schema_source.properties") == []


def test_signature_schema_uses_effective_nested_annotated_description():
    InnerDescription = Annotated[str, Field(description="Inner description.")]
    OuterConstraint = Annotated[InnerDescription, Field(min_length=1)]
    OuterDescription = Annotated[InnerDescription, Field(description="Outer description.")]

    def schema_source(inherited_value: OuterConstraint, overridden_value: OuterDescription) -> None:
        return None

    model = create_model_from_signature(schema_source, "schema_source")
    assert model is not None

    properties = model.model_json_schema()["properties"]
    assert properties["inherited_value"]["description"] == "Inner description."
    assert properties["overridden_value"]["description"] == "Outer description."


def test_signature_schema_reads_deep_union_annotated_description():
    InnerDescription = Annotated[str, Field(description="Deep union branch description.")]
    OuterConstraint = Annotated[InnerDescription, Field(min_length=1)]

    def schema_source(value: OuterConstraint | None = None) -> None:
        return None

    model = create_model_from_signature(schema_source, "schema_source")
    assert model is not None

    properties = model.model_json_schema()["properties"]
    assert properties["value"]["description"] == "Deep union branch description."


def test_signature_schema_omits_description_for_undocumented_union():
    def schema_source(value: str | int | None = None) -> None:
        return None

    model = create_model_from_signature(schema_source, "schema_source")
    assert model is not None

    properties = model.model_json_schema()["properties"]
    assert "description" not in properties["value"]


def test_signature_schema_rejects_conflicting_union_descriptions():
    FirstShape = Annotated[str, Field(description="First branch description.")]
    SecondShape = Annotated[int, Field(description="Second branch description.")]

    def schema_source(value: FirstShape | SecondShape) -> None:
        return None

    with pytest.raises(ValueError, match="Conflicting Field descriptions in union annotation"):
        create_model_from_signature(schema_source, "schema_source")


def test_goal_wait_until_schema_uses_parameter_descriptions():
    from tools.goals.primitives import wait_until

    properties = wait_until.get().input_schema_openai["properties"]

    assert (
        properties["purpose"]["description"]
        == "User-visible reason the active goal is pausing, without workflow/node implementation details."
    )
    assert (
        properties["duration_value"]["description"]
        == "Required only for timer waits. Positive duration value paired with duration_unit."
    )
    assert (
        properties["event_id"]["description"]
        == "Exact catalog event_id copied from list_goal_wait_events, such as calendar.event_updated or "
        "slack.message_posted. Use this single field for event waits; do not split it into source/event_type."
    )
    assert "timeout_value" not in properties
    assert "property_filter" not in properties
    assert _placeholder_schema_paths(properties, "wait_until.properties") == []


def test_registered_tool_schemas_do_not_emit_parameter_placeholders():
    discovery = import_tool_modules("tools")
    registered_tools = tool_registry.list_all_tools()

    assert discovery.loaded_modules, "Expected tool discovery to import tool modules"
    assert registered_tools, "Expected tool discovery to register tools"

    placeholders = []
    for registered_tool in registered_tools:
        schema = registered_tool.input_schema_openai
        placeholders.extend(_placeholder_schema_paths(schema, registered_tool.name))

    assert placeholders == [], f"Found placeholders: {placeholders}"


@pytest.mark.asyncio
async def test_signature_schema_rejects_extra_arguments():
    def echo_x(x: int) -> int:
        return x

    tool = Tool(name=f"signature_extra_{uuid.uuid4().hex}", description="signature extra", func=echo_x)
    events = []
    async for event in tool.run(
        runtime=build_tool_runtime_context(call_id="test_tool_run_298"),
        input={"x": 1, "typo": True},
        stream=False,
        verbose=False,
    ):
        events.append(event)

    err = next(e for e in events if e.type == EventType.ERROR)
    assert isinstance(err.content, dict)
    assert err.content.get("error_type") == "ToolValidationError"
    assert isinstance(err.content.get("error_info"), dict)
    # ``error_message`` lives once at the event's top level; ``error_info`` is the
    # structured home for tool identity/inputs.
    assert "Unknown parameter 'typo'" in err.content["error_message"]
    assert "x" in err.content["error_message"]


def test_tool_registration_rejects_unresolvable_forward_ref_with_tool_name():
    tool_name = f"broken_forward_ref_{uuid.uuid4().hex}"

    def broken_tool(payload: "MissingPayload") -> str:  # noqa: F821 - intentionally unresolved.
        return str(payload)

    with pytest.raises(MalformedSchemaError) as exc_info:
        Tool(name=tool_name, description="broken", func=broken_tool)

    message = str(exc_info.value)
    assert tool_name in message
    assert "payload" in message
    assert "MissingPayload" in message


def test_create_model_from_signature_reports_only_matching_unresolved_forward_ref_parameters():
    def broken_tool(payload: "MissingPayload", unrelated: "list[MissingPayloadExtra]") -> str:  # noqa: F821
        return str(payload or unrelated)

    with pytest.raises(MalformedSchemaError) as exc_info:
        create_model_from_signature(broken_tool, "broken_tool")

    assert exc_info.value.details["unresolved_name"] == "MissingPayload"
    assert exc_info.value.details["parameters"] == ["payload"]


def test_tool_registration_rejects_empty_schema_for_public_parameters():
    tool_name = f"empty_schema_{uuid.uuid4().hex}"

    def needs_query(query: str) -> str:
        return query

    with pytest.raises(MalformedSchemaError, match="declares public parameters"):
        Tool(
            name=tool_name,
            description="empty schema",
            func=needs_query,
            args_schema={"type": "object", "properties": {}, "required": []},
        )


def test_refresh_function_contract_rejects_public_parameters_without_schema(monkeypatch):
    def no_params() -> str:
        return "ok"

    def needs_query(query: str) -> str:
        return query

    tool = Tool(name=f"refresh_empty_schema_{uuid.uuid4().hex}", description="empty refresh schema", func=no_params)
    monkeypatch.setattr(tool, "_generate_schema", lambda: None)

    with pytest.raises(MalformedSchemaError, match="declares public parameters"):
        tool.refresh_function_contract(func=needs_query, description="needs query", param_descriptions={})


@pytest.mark.asyncio
async def test_schema_parameter_round_trips_to_function_kwarg():
    seen: dict[str, str] = {}

    def schema_tool(schema: str) -> str:
        seen["schema"] = schema
        return schema

    tool = Tool(name=f"schema_tool_{uuid.uuid4().hex}", description="schema", func=schema_tool)
    events = []
    async for event in tool.run(
        runtime=build_tool_runtime_context(call_id="test_tool_run_376"),
        input={"schema": "public-name"},
        stream=False,
        verbose=False,
    ):
        events.append(event)

    assert seen["schema"] == "public-name"
    assert not any(e.type == EventType.ERROR for e in events)


@pytest.mark.asyncio
async def test_framework_injected_context_params_override_model_payload():
    seen: dict[str, str | None] = {}

    def context_probe(query: str, conversation_id: str | None = None, message_id: str | None = None) -> dict:
        seen["query"] = query
        seen["conversation_id"] = conversation_id
        seen["message_id"] = message_id
        return dict(seen)

    tool = Tool(name=f"context_probe_{uuid.uuid4().hex}", description="context probe", func=context_probe)

    assert "conversation_id" not in tool.input_schema_openai["properties"]
    assert "message_id" not in tool.input_schema_openai["properties"]

    events = []
    async for event in tool.run(
        runtime=build_tool_runtime_context(
            call_id="test_tool_run_399", conversation_id="runtime-conv", message_id="runtime-msg"
        ),
        input={"query": "find", "conversation_id": "spoofed-conv", "message_id": "spoofed-msg"},
        conversation_id="runtime-conv",
        message_id="runtime-msg",
        stream=False,
        verbose=False,
    ):
        events.append(event)

    assert seen == {"query": "find", "conversation_id": "runtime-conv", "message_id": "runtime-msg"}
    assert not any(event.type == EventType.ERROR for event in events)
    assert any(
        event.type == EventType.END and isinstance(event.content, dict) and event.content.get("result") == dict(seen)
        for event in events
    )


@pytest.mark.asyncio
async def test_reserved_context_param_cannot_be_model_supplied():
    seen: dict[str, str] = {}

    def context_filter(conversation_id: str) -> str:
        seen["conversation_id"] = conversation_id
        return conversation_id

    tool = Tool(
        name=f"context_filter_{uuid.uuid4().hex}",
        description="context filter",
        func=context_filter,
    )

    assert "conversation_id" not in tool.input_schema_openai["properties"]

    events = []
    async for event in tool.run(
        runtime=build_tool_runtime_context(call_id="test_tool_run_433", conversation_id="runtime-conv"),
        input={"conversation_id": "model-supplied-conv"},
        conversation_id="runtime-conv",
        stream=False,
        verbose=False,
    ):
        events.append(event)

    assert seen == {"conversation_id": "runtime-conv"}
    assert not any(event.type == EventType.ERROR for event in events)


@pytest.mark.asyncio
async def test_domain_specific_context_filter_remains_model_supplied():
    seen: dict[str, str] = {}

    def public_filter(target_conversation_id: str) -> str:
        seen["target_conversation_id"] = target_conversation_id
        return target_conversation_id

    tool = Tool(
        name=f"public_filter_{uuid.uuid4().hex}",
        description="public filter",
        func=public_filter,
    )

    assert "target_conversation_id" in tool.input_schema_openai["properties"]

    events = []
    async for event in tool.run(
        runtime=build_tool_runtime_context(call_id="test_tool_run_462", conversation_id="runtime-conv"),
        input={"target_conversation_id": "model-supplied-conv"},
        conversation_id="runtime-conv",
        stream=False,
        verbose=False,
    ):
        events.append(event)

    assert seen == {"target_conversation_id": "model-supplied-conv"}
    assert not any(event.type == EventType.ERROR for event in events)


@pytest.mark.asyncio
async def test_credentials_are_hidden_from_schema_and_injected_into_direct_tools():
    def credential_probe(query: str, credentials: dict) -> dict:
        token = credentials["token"]
        credentials["token"] = "mutated"
        return {"query": query, "token": token}

    tool = Tool(
        name=f"credential_probe_{uuid.uuid4().hex}",
        description="credential probe",
        func=credential_probe,
        credentials={"token": "secret-token"},
        client_dependencies=["example_crm"],
    )

    assert "credentials" not in tool.input_schema_openai["properties"]
    assert tool.to_dict()["client_dependencies"] == ["example_crm"]
    assert tool.to_dict()["has_credentials"] is True

    events = []
    async for event in tool.run(
        runtime=build_tool_runtime_context(call_id="test_tool_run_494"),
        input={"query": "acme"},
        stream=False,
        verbose=False,
    ):
        events.append(event)

    assert any(
        e.type == EventType.END
        and isinstance(e.content, dict)
        and e.content.get("result") == {"query": "acme", "token": "secret-token"}
        for e in events
    )
    assert tool.credentials == {"token": "secret-token"}


@pytest.mark.asyncio
async def test_secure_function_code_receives_hidden_credentials(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "test")
    tool = Tool(
        name=f"secure_credential_probe_{uuid.uuid4().hex}",
        description="secure credential probe",
        function_code=(
            "def secure_credential_probe(query: str, credentials: dict) -> dict:\n"
            "    return {'query': query, 'token': credentials['token']}\n"
        ),
        credentials={"token": "secure-token"},
        args_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "credentials": {"type": "object"},
            },
            "required": ["query", "credentials"],
        },
    )

    assert "credentials" not in tool.input_schema_openai["properties"]
    assert "credentials" not in tool.input_schema_openai.get("required", [])

    result = await tool._execute_securely({"query": "acme"}, None)  # type: ignore[arg-type]

    assert result == {"query": "acme", "token": "secure-token"}


@pytest.mark.asyncio
async def test_credentials_only_tool_runs_without_public_schema():
    def credential_only(credentials: dict) -> str:
        return credentials["token"]

    tool = Tool(
        name=f"credential_only_{uuid.uuid4().hex}",
        description="credential only",
        func=credential_only,
        credentials={"token": "secret-token"},
    )

    assert "credentials" not in tool.input_schema_openai["properties"]

    events = []
    async for event in tool.run(
        runtime=build_tool_runtime_context(call_id="test_tool_run_550"),
        input={"credentials": {"token": "user-supplied"}, "ignored": "extra"},
        stream=False,
        verbose=False,
    ):
        events.append(event)

    assert any(
        e.type == EventType.END and isinstance(e.content, dict) and e.content.get("result") == "secret-token"
        for e in events
    )


@pytest.mark.asyncio
async def test_optional_public_args_are_preserved_with_hidden_credentials():
    def credential_probe(credentials: dict, query: str = "default") -> dict:
        return {"query": query, "token": credentials["token"]}

    tool = Tool(
        name=f"credential_optional_{uuid.uuid4().hex}",
        description="credential optional arg probe",
        func=credential_probe,
        credentials={"token": "secret-token"},
    )

    events = []
    async for event in tool.run(
        runtime=build_tool_runtime_context(call_id="test_tool_run_576"),
        input={"query": "acme"},
        stream=False,
        verbose=False,
    ):
        events.append(event)

    assert any(
        e.type == EventType.END
        and isinstance(e.content, dict)
        and e.content.get("result") == {"query": "acme", "token": "secret-token"}
        for e in events
    )


def test_parse_tool_input_invalid_json_raises_tool_validation_error():
    with pytest.raises(ToolValidationError):
        parse_tool_input_to_args(tool_name="t", raw_input="{not-json")


def test_ask_question_tool_is_scoped_to_user_facing_agents():
    from agents import register_agent_implementations
    from agents.tool_defaults import SYSTEM_AGENT_TOOL_DEFAULTS
    from config.settings import MAIN_AGENT_NAME
    from framework.agents.agent_factory import AgentFactory
    from tools.internal import ask_question as ask_question_module

    register_agent_implementations()
    tool_name = ask_question_module.ask_question.get().name
    target_agents = {agent_name for agent_name, tools in SYSTEM_AGENT_TOOL_DEFAULTS.items() if tool_name in tools}

    assert target_agents <= set(AgentFactory.list_implementations())
    assert MAIN_AGENT_NAME in target_agents
    assert "SnowflakeAgent" in target_agents
    assert "ModelCouncilAgent" not in target_agents


def test_ask_question_tool_description_carries_ask_policy_triggers():
    from tools.internal import ask_question as ask_question_module

    description = ask_question_module.ask_question.get().get_tool_definition()["function"]["description"]
    description = description.lower()

    assert "hard to reverse and materially ambiguous" in description
    assert "access or credentials" in description
    assert "genuinely underdetermined" in description
    assert "state the reasonable assumption and proceed" in description


@pytest.mark.asyncio
async def test_always_cache_serializes_once_off_loop(monkeypatch):
    """cache='always' tools serialize the payload exactly once, that single
    encode is offloaded via ``asyncio.to_thread`` (H2: keep multi-MB
    json.dumps off the event loop), and ``ResultCache.store`` receives the
    pre-encoded string plus its byte length without re-serializing."""
    result = {"items": [1, 2, 3]}
    store_calls: list[tuple[str, int]] = []
    cached_at = datetime(2026, 5, 31, 12, 0, 0, tzinfo=timezone.utc)
    expires_at = cached_at + timedelta(hours=1)

    async def _store_ref(conversation_id, encoded_data, encoded_byte_length, *, items_key=None, ttl_seconds=None):  # noqa: ARG001
        store_calls.append((encoded_data, encoded_byte_length))
        return CachedResultRef(cache_id="cr_000000abcdef", cached_at=cached_at, expires_at=expires_at)

    class _Cache:
        store_ref = staticmethod(_store_ref)

    tool_name = f"always_cache_{uuid.uuid4().hex}"
    register_cached_tool(
        tool_name=tool_name,
        summarizer=lambda r: {"count": len(r["items"])},
    )
    try:
        monkeypatch.setattr("framework.tools.result_summarizers.get_result_cache", lambda: _Cache())

        real_dumps = json.dumps
        payload_dumps_calls = 0

        def _counting_dumps(obj, *args, **kwargs):
            nonlocal payload_dumps_calls
            if obj is result:
                payload_dumps_calls += 1
            return real_dumps(obj, *args, **kwargs)

        monkeypatch.setattr("framework.tools.result_summarizers.json.dumps", _counting_dumps)

        to_thread_calls: list[object] = []
        real_to_thread = asyncio.to_thread

        async def _tracking_to_thread(func, *args, **kwargs):
            to_thread_calls.append(func)
            return await real_to_thread(func, *args, **kwargs)

        monkeypatch.setattr("framework.tools.result_summarizers.asyncio.to_thread", _tracking_to_thread)

        cached = await cache_large_result(result, tool_name, "conv-1", mode="always")

        assert cached == {
            "cache_id": "cr_000000abcdef",
            "tool_name": tool_name,
            "summary": {"count": 3},
            "cached_at": "2026-05-31T12:00:00+00:00",
            "expires_at": "2026-05-31T13:00:00+00:00",
        }
        # Exactly one json.dumps of the payload, and it ran inside to_thread.
        assert payload_dumps_calls == 1
        assert to_thread_calls == [json.dumps]
        # store got the same single serialization, with a consistent byte length.
        canonical = real_dumps(result, ensure_ascii=False, separators=(",", ":"), default=str)
        assert store_calls == [(canonical, len(canonical.encode("utf-8")))]
    finally:
        # register_cached_tool writes the module-global _REGISTRY; a leaked
        # uuid-named entry fails the registry sweep in
        # tests/unit/framework/test_result_summarizer_cache.py, which requires
        # every declared entry to be a registered tool.
        result_summarizers._REGISTRY.pop(tool_name, None)


@pytest.mark.asyncio
async def test_cancelled_error_propagates_out_of_run():
    def cancel_now() -> None:
        raise asyncio.CancelledError()

    tool = Tool(
        name=f"cancel_{uuid.uuid4().hex}",
        description="cancel",
        func=cancel_now,
    )

    async def consume():
        async for _ in tool.run(
            runtime=build_tool_runtime_context(call_id="test_tool_run_701"),
            input=json.dumps({}),
            stream=False,
            verbose=False,
        ):
            pass

    with pytest.raises(asyncio.CancelledError):
        await consume()


@pytest.mark.asyncio
async def test_sync_tool_cancellation_does_not_wait_for_blocking_function():
    started = threading.Event()
    release = threading.Event()

    def blocking_sync_tool() -> dict[str, bool]:
        started.set()
        release.wait(timeout=5.0)
        return {"released": release.is_set()}

    tool = Tool(
        name=f"sync_cancel_{uuid.uuid4().hex}",
        description="sync cancel",
        func=blocking_sync_tool,
    )
    token = asyncio.Event()

    async def consume():
        return [
            event
            async for event in tool.run(
                runtime=build_tool_runtime_context(call_id="test_tool_run_728", cancellation_token=token),
                input=json.dumps({}),
                stream=False,
                verbose=False,
                cancellation_token=token,
            )
        ]

    task = asyncio.create_task(consume())
    for _ in range(100):
        if started.is_set():
            break
        await asyncio.sleep(0.01)
    assert started.is_set()

    began_cancel = time.monotonic()
    token.set()
    events = await asyncio.wait_for(task, timeout=0.5)
    release.set()
    await asyncio.sleep(0.05)

    assert time.monotonic() - began_cancel < 0.5
    cancelled_end = next(
        event
        for event in events
        if event.type == EventType.END
        and isinstance(event.content, dict)
        and event.content.get("result", {}).get("terminal_outcome") == TERMINAL_OUTCOME_USER_STOPPED
    )
    assert cancelled_end.metadata.additional_data["execution_status"] == "cancelled"


@pytest.mark.asyncio
async def test_sync_tool_thread_receives_caller_contextvars():
    marker = contextvars.ContextVar("sync_tool_marker", default="unset")

    def contextvar_probe() -> dict[str, str]:
        return {"marker": marker.get()}

    tool = Tool(
        name=f"sync_contextvars_{uuid.uuid4().hex}",
        description="sync contextvars",
        func=contextvar_probe,
    )
    marker.set("caller-value")

    events = [
        event
        async for event in tool.run(
            runtime=build_tool_runtime_context(call_id="test_tool_run_774"),
            input=json.dumps({}),
            stream=False,
            verbose=False,
        )
    ]

    assert any(
        event.type == EventType.END
        and isinstance(event.content, dict)
        and event.content.get("result") == {"marker": "caller-value"}
        for event in events
    )


@pytest.mark.asyncio
async def test_sync_tool_thread_preserves_request_cache_mutations():
    clear_context()
    request_cache = ensure_request_cache()

    def request_cache_probe() -> dict[str, bool]:
        tool_cache = ensure_request_cache()
        tool_cache["sync_tool_probe"] = "seen"
        return {"same_cache": tool_cache is request_cache}

    tool = Tool(
        name=f"sync_request_cache_{uuid.uuid4().hex}",
        description="sync request cache",
        func=request_cache_probe,
    )

    try:
        events = [
            event
            async for event in tool.run(
                runtime=build_tool_runtime_context(call_id="test_tool_run_801"),
                input=json.dumps({}),
                stream=False,
                verbose=False,
            )
        ]
    finally:
        clear_context()

    assert request_cache["sync_tool_probe"] == "seen"
    assert any(
        event.type == EventType.END
        and isinstance(event.content, dict)
        and event.content.get("result") == {"same_cache": True}
        for event in events
    )


@pytest.mark.asyncio
async def test_async_generator_tool_forwards_event_chunks_directly():
    async def question_stream():
        yield Event(
            type=EventType.QUESTION_REQUIRED,
            call_id="question_call",
            content={"id": "q1", "tool_name": "ask_question"},
        )
        yield {"status": "answered"}

    tool = Tool(
        name=f"question_stream_{uuid.uuid4().hex}",
        description="emit typed question events from generator",
        func=question_stream,
    )

    events = []
    async for event in tool.run(
        runtime=build_tool_runtime_context(call_id="test_tool_run_831"),
        input=json.dumps({}),
        stream=False,
        verbose=False,
    ):
        events.append(event)

    required = [e for e in events if e.type == EventType.QUESTION_REQUIRED]
    assert len(required) == 1
    assert required[0].content == {"id": "q1", "tool_name": "ask_question"}
    assert required[0].seq is not None

    # Ensure question event is not wrapped as a DELTA payload.
    assert not any(
        e.type == EventType.DELTA and isinstance(e.content, dict) and e.content.get("id") == "q1" for e in events
    )


@pytest.mark.asyncio
async def test_async_generator_tool_rejects_multiple_terminal_chunks():
    async def multi_terminal_stream():
        yield {"first": True}
        yield {"second": True}

    tool = Tool(
        name=f"multi_terminal_stream_{uuid.uuid4().hex}",
        description="stream with two terminal chunks",
        func=multi_terminal_stream,
    )
    context = ExecutionContext(call_id="multi_terminal_call")
    events = []

    with pytest.raises(ToolExecutionError) as exc_info:
        async for event in tool._emit_result_events(multi_terminal_stream(), context, timeout_seconds=None):
            events.append(event)

    assert exc_info.value.error_type == "MULTIPLE_TERMINAL_RESULTS"
    assert [event.content for event in events if event.type == EventType.DELTA] == [{"first": True}]


@pytest.mark.asyncio
async def test_event_only_generator_own_end_result_is_reflected_in_parent_end():
    async def event_only_stream():
        yield Event.end(
            call_id="tool_call",
            result={"status": "ok", "value": 42},
        )

    tool = Tool(
        name=f"event_only_stream_{uuid.uuid4().hex}",
        description="event-only stream should still set parent result",
        func=event_only_stream,
    )

    events = []
    async for event in tool.run(
        runtime=build_tool_runtime_context(call_id="tool_call"),
        input=json.dumps({}),
        call_id="tool_call",
        stream=False,
        verbose=False,
    ):
        events.append(event)

    assert events
    assert events[-1].type == EventType.END
    assert isinstance(events[-1].content, dict)
    assert events[-1].content.get("result") == {"status": "ok", "value": 42}


@pytest.mark.asyncio
async def test_async_generator_tool_forwards_nested_end_events():
    async def nested_event_stream():
        yield Event.start(
            call_id="nested_call",
            name="NestedTool",
            role="tool",
            input={},
            parent_call_id="tool_call",
            root_call_id="tool_call",
        )
        yield Event.end(
            call_id="nested_call",
            result={"nested": "done"},
            parent_call_id="tool_call",
            root_call_id="tool_call",
        )
        yield Event.end(
            call_id="tool_call",
            result={"tool": "done"},
        )

    tool = Tool(
        name=f"nested_event_stream_{uuid.uuid4().hex}",
        description="event stream should preserve nested lifecycle events",
        func=nested_event_stream,
    )

    events = []
    async for event in tool.run(
        runtime=build_tool_runtime_context(call_id="tool_call"),
        input=json.dumps({}),
        call_id="tool_call",
        stream=False,
        verbose=True,
    ):
        events.append(event)

    nested_end = [
        event
        for event in events
        if (
            event.type == EventType.END
            and event.call_id == "nested_call"
            and event.content.get("result") == {"nested": "done"}
        )
    ]
    tool_ends = [event for event in events if event.type == EventType.END and event.call_id == "tool_call"]

    assert len(nested_end) == 1
    assert len(tool_ends) == 1
    assert tool_ends[0] is events[-1]
    assert tool_ends[0].content.get("result") == {"tool": "done"}


@pytest.mark.asyncio
async def test_async_generator_skips_none_raw_chunks():
    async def stream_with_none():
        yield None
        yield "ok"

    tool = Tool(
        name=f"stream_with_none_{uuid.uuid4().hex}",
        description="stream that emits a None raw chunk",
        func=stream_with_none,
    )

    events = []
    async for event in tool.run(
        runtime=build_tool_runtime_context(call_id="test_tool_run_953"),
        input=json.dumps({}),
        stream=True,
        verbose=False,
    ):
        events.append(event)

    delta_contents = [e.content for e in events if e.type == EventType.DELTA]
    assert None not in delta_contents
    assert "ok" in delta_contents


@pytest.mark.asyncio
async def test_ask_question_tool_preserves_typed_question_events(monkeypatch: pytest.MonkeyPatch):
    from tools.internal import ask_question as ask_question_module

    class StubQuestionManager:
        def register_request(self, request):
            response_future = asyncio.get_running_loop().create_future()
            response_future.set_result(
                ask_question_module.QuestionResponse(
                    request_id=request.id,
                    responder="unit-test",
                    answers={"q1": "a"},
                )
            )
            return response_future

        async def cancel_request(self, _request_id: str) -> bool:
            return True

    monkeypatch.setattr(
        ask_question_module,
        "get_question_manager",
        lambda: StubQuestionManager(),
    )

    ask_question_tool = ask_question_module.ask_question.get()
    payload = {
        "questions": [
            {
                "id": "q1",
                "prompt": "Pick one",
                "options": [
                    {"id": "a", "label": "Option A"},
                    {"id": "b", "label": "Option B"},
                ],
            }
        ]
    }

    events = []
    async for event in ask_question_tool.run(
        runtime=build_tool_runtime_context(call_id="test_tool_run_1001"),
        input=json.dumps(payload),
        stream=True,
        verbose=False,
    ):
        events.append(event)

    required = [e for e in events if e.type == EventType.QUESTION_REQUIRED]
    answered = [e for e in events if e.type == EventType.QUESTION_ANSWERED]
    assert len(required) == 1
    assert len(answered) == 1
    assert required[0].content["tool_name"] == "ask_question"
    assert answered[0].content["answers"] == {"q1": "a"}

    wrapped_question_types = {
        EventType.QUESTION_REQUIRED.value,
        EventType.QUESTION_ANSWERED.value,
        EventType.QUESTION_TIMEOUT.value,
    }

    def _is_wrapped_question_delta(event: Event) -> bool:
        if event.type != EventType.DELTA or not isinstance(event.content, dict):
            return False
        delta_type = event.content.get("type")
        if isinstance(delta_type, EventType):
            delta_type = delta_type.value
        return delta_type in wrapped_question_types

    assert not any(_is_wrapped_question_delta(e) for e in events)
    assert any(
        e.type == EventType.DELTA and isinstance(e.content, dict) and e.content.get("status") == "answered"
        for e in events
    )


@pytest.mark.asyncio
async def test_ask_question_noninteractive_returns_question_without_wait(monkeypatch: pytest.MonkeyPatch):
    from tools.internal import ask_question as ask_question_module

    class StubQuestionManager:
        def register_request(self, request):  # pragma: no cover - must not be reached
            raise AssertionError(f"non-interactive ask_question registered pending request {request.id}")

    monkeypatch.setattr(
        ask_question_module,
        "get_question_manager",
        lambda: StubQuestionManager(),
    )

    ask_question_tool = ask_question_module.ask_question.get()
    payload = {
        "questions": [
            {
                "id": "q1",
                "prompt": "Which account should I use?",
                "allow_freeform": True,
            }
        ]
    }

    events = [
        event
        async for event in ask_question_tool.run(
            input=json.dumps(payload),
            stream=True,
            verbose=False,
            runtime=build_tool_runtime_context(
                call_id="question_call",
                request_context=RuntimeContext(interactive_client=False),
            ),
        )
    ]

    required = [event for event in events if event.type == EventType.QUESTION_REQUIRED]
    assert len(required) == 1
    assert required[0].content["questions"][0]["prompt"] == "Which account should I use?"
    assert not any(event.type == EventType.QUESTION_TIMEOUT for event in events)
    result = next(
        event.content for event in events if event.type == EventType.DELTA and isinstance(event.content, dict)
    )
    assert result["status"] == "needs_user_response"
    assert result["timed_out"] is False
    assert result["questions"] == required[0].content["questions"]


def test_ask_question_schema_allows_freeform_questions_without_options():
    from tools.internal import ask_question as ask_question_module

    schema = ask_question_module.ask_question.get().input_schema_openai
    questions_schema = schema["properties"]["questions"]
    question_schema = questions_schema["items"]
    option_schema = question_schema["properties"]["options"]
    option_item_schema = option_schema["items"]

    assert schema["required"] == ["questions"]
    assert questions_schema["minItems"] == 1
    assert questions_schema["maxItems"] == ask_question_module._MAX_QUESTIONS
    assert question_schema["required"] == ["id", "prompt"]
    assert question_schema["properties"]["prompt"]["minLength"] == 1
    assert question_schema["properties"]["prompt"]["maxLength"] == ask_question_module._MAX_PROMPT_CHARS
    assert "options" in question_schema["properties"]
    assert "options" not in question_schema["required"]
    assert option_schema["maxItems"] == ask_question_module._MAX_OPTIONS_PER_QUESTION
    assert option_item_schema["properties"]["id"]["maxLength"] == ask_question_module._MAX_OPTION_ID_CHARS
    assert option_item_schema["properties"]["label"]["maxLength"] == ask_question_module._MAX_OPTION_LABEL_CHARS


def test_ask_question_schema_rejects_runtime_limit_violations():
    from tools.internal import ask_question as ask_question_module

    schema = ask_question_module.ask_question.get().input_schema_openai
    question = {"id": "q", "prompt": "Pick one", "allow_freeform": True}
    options = [{"id": f"option-{index}", "label": f"Option {index}"} for index in range(2)]

    with pytest.raises(JsonSchemaValidationError):
        validate({"questions": []}, schema)

    with pytest.raises(JsonSchemaValidationError):
        validate({"questions": [question, question, question, question]}, schema)

    with pytest.raises(JsonSchemaValidationError):
        validate({"questions": [{"id": "q", "prompt": "", "allow_freeform": True}]}, schema)

    with pytest.raises(JsonSchemaValidationError):
        validate({"questions": [{"id": "q", "prompt": "x" * 501, "allow_freeform": True}]}, schema)

    with pytest.raises(JsonSchemaValidationError):
        validate({"questions": [{"id": "q", "prompt": "Pick one", "options": options * 5}]}, schema)

    with pytest.raises(JsonSchemaValidationError):
        validate(
            {"questions": [{"id": "q", "prompt": "Pick one", "options": [{"id": "x" * 81, "label": "Valid"}]}]},
            schema,
        )

    with pytest.raises(JsonSchemaValidationError):
        validate(
            {"questions": [{"id": "q", "prompt": "Pick one", "options": [{"id": "valid", "label": "x" * 161}]}]},
            schema,
        )


def test_ask_question_exposes_nested_parameter_type_hints():
    from tools.internal import ask_question as ask_question_module

    type_hints = ask_question_module.ask_question.get().parameter_type_hints

    assert type_hints["questions"] == "QuestionPayload[]"
    assert type_hints["questions.id"] == "str"
    assert type_hints["questions.options"] == "QuestionOptionPayload[]"
    assert type_hints["questions.options.label"] == "str"
    assert type_hints["questions.allow_freeform"] == "bool"


@pytest.mark.asyncio
async def test_ask_question_tool_accepts_freeform_without_options(monkeypatch: pytest.MonkeyPatch):
    from tools.internal import ask_question as ask_question_module

    captured_questions = []

    class StubQuestionManager:
        def register_request(self, request):
            captured_questions.extend(request.questions)
            response_future = asyncio.get_running_loop().create_future()
            response_future.set_result(
                ask_question_module.QuestionResponse(
                    request_id=request.id,
                    responder="unit-test",
                    answers={"account": "Acme Corp"},
                )
            )
            return response_future

        async def cancel_request(self, _request_id: str) -> bool:
            return True

    monkeypatch.setattr(
        ask_question_module,
        "get_question_manager",
        lambda: StubQuestionManager(),
    )

    ask_question_tool = ask_question_module.ask_question.get()
    payload = {
        "questions": [
            {
                "id": "account",
                "prompt": "Which account?",
                "allow_freeform": True,
            }
        ]
    }

    events = []
    async for event in ask_question_tool.run(
        runtime=build_tool_runtime_context(call_id="test_tool_run_1191"),
        input=json.dumps(payload),
        stream=True,
        verbose=False,
    ):
        events.append(event)

    required = [e for e in events if e.type == EventType.QUESTION_REQUIRED]
    assert len(required) == 1
    assert required[0].content["questions"][0]["options"] == []
    assert captured_questions[0].allow_freeform is True
    assert captured_questions[0].options == []
    assert any(e.type == EventType.QUESTION_ANSWERED for e in events)
    end_event = [e for e in events if e.type == EventType.END][-1]
    assert end_event.metadata.additional_data["terminal_outcome"] == TERMINAL_OUTCOME_QUESTION_ANSWERED
    assert end_event.metadata.additional_data["execution_status"] == "completed"


@pytest.mark.asyncio
async def test_ask_question_tool_surfaces_timeout_as_timeout(monkeypatch: pytest.MonkeyPatch):
    from tools.internal import ask_question as ask_question_module

    class StubQuestionManager:
        def register_request(self, request):
            response_future = asyncio.get_running_loop().create_future()
            response_future.set_result(
                ask_question_module.QuestionResponse(
                    request_id=request.id,
                    responder="system",
                    answers={},
                    timed_out=True,
                )
            )
            return response_future

        async def cancel_request(self, _request_id: str) -> bool:
            return True

    monkeypatch.setattr(
        ask_question_module,
        "get_question_manager",
        lambda: StubQuestionManager(),
    )

    ask_question_tool = ask_question_module.ask_question.get()
    payload = {
        "questions": [
            {
                "id": "q1",
                "prompt": "Pick one",
                "options": [
                    {"id": "a", "label": "Option A"},
                    {"id": "b", "label": "Option B"},
                ],
            }
        ]
    }

    events = []
    async for event in ask_question_tool.run(
        runtime=build_tool_runtime_context(call_id="test_tool_run_1246"),
        input=json.dumps(payload),
        stream=True,
        verbose=False,
    ):
        events.append(event)

    assert any(e.type == EventType.QUESTION_REQUIRED for e in events)
    timeout_events = [e for e in events if e.type == EventType.QUESTION_TIMEOUT]
    assert len(timeout_events) == 1
    assert timeout_events[0].content["status"] == "timeout"
    assert timeout_events[0].content["timed_out"] is True
    assert timeout_events[0].metadata.additional_data["terminal_outcome"] == TERMINAL_OUTCOME_QUESTION_TIMEOUT
    assert not any(e.type == EventType.QUESTION_ANSWERED for e in events)
    assert any(
        e.type == EventType.DELTA
        and isinstance(e.content, dict)
        and e.content.get("status") == "timeout"
        and e.content.get("timed_out") is True
        and e.content.get("terminal_outcome") == TERMINAL_OUTCOME_QUESTION_TIMEOUT
        for e in events
    )
    end_event = [e for e in events if e.type == EventType.END][-1]
    assert end_event.metadata.additional_data["terminal_outcome"] == TERMINAL_OUTCOME_QUESTION_TIMEOUT
    assert end_event.metadata.additional_data["execution_status"] == "completed"


@pytest.mark.asyncio
async def test_ask_question_wakes_on_cancellation(monkeypatch: pytest.MonkeyPatch):
    from tools.internal import ask_question as ask_question_module

    cancelled_requests: list[str] = []

    class StubQuestionManager:
        def register_request(self, request):
            self.request_id = request.id
            return asyncio.get_running_loop().create_future()

        async def cancel_request(self, request_id: str) -> bool:
            cancelled_requests.append(request_id)
            return True

    stub_manager = StubQuestionManager()
    monkeypatch.setattr(
        ask_question_module,
        "get_question_manager",
        lambda: stub_manager,
    )

    ask_question_tool = ask_question_module.ask_question.get()
    cancellation_token = asyncio.Event()
    payload = {
        "questions": [
            {
                "id": "q1",
                "prompt": "Pick one",
                "options": [
                    {"id": "a", "label": "Option A"},
                    {"id": "b", "label": "Option B"},
                ],
            }
        ]
    }

    events = []
    async for event in ask_question_tool.run(
        runtime=build_tool_runtime_context(call_id="ask_cancel_test", cancellation_token=cancellation_token),
        input=json.dumps(payload),
        stream=True,
        verbose=False,
        call_id="ask_cancel_test",
        cancellation_token=cancellation_token,
    ):
        events.append(event)
        if event.type == EventType.QUESTION_REQUIRED:
            cancellation_token.set()

    assert cancelled_requests == [stub_manager.request_id]
    error_events = [e for e in events if e.type == EventType.ERROR]
    assert not error_events
    end_events = [e for e in events if e.type == EventType.END]
    assert len(end_events) == 1
    result = end_events[0].content["result"]
    assert result["cancelled"] is True
    assert result["terminal_outcome"] == TERMINAL_OUTCOME_USER_STOPPED
    assert end_events[0].metadata.additional_data["execution_status"] == "cancelled"
    assert end_events[0].metadata.additional_data["terminal_outcome"] == TERMINAL_OUTCOME_USER_STOPPED


@pytest.mark.asyncio
async def test_user_interaction_generator_is_not_preempted_by_tool_timeout(
    monkeypatch: pytest.MonkeyPatch,
):
    from tools.internal import ask_question as ask_question_module

    class StubQuestionManager:
        def register_request(self, request):
            response_future = asyncio.get_running_loop().create_future()

            async def _resolve():
                await asyncio.sleep(0.1)
                response_future.set_result(
                    ask_question_module.QuestionResponse(
                        request_id=request.id,
                        responder="unit-test",
                        answers={"q1": "a"},
                    )
                )

            asyncio.create_task(_resolve())
            return response_future

        async def cancel_request(self, _request_id: str) -> bool:
            return True

    monkeypatch.setattr(
        ask_question_module,
        "get_question_manager",
        lambda: StubQuestionManager(),
    )

    ask_question_tool = ask_question_module.ask_question.get()
    original_timeout = ask_question_tool.timeout
    ask_question_tool.timeout = 0.05
    payload = {
        "questions": [
            {
                "id": "q1",
                "prompt": "Pick one",
                "options": [
                    {"id": "a", "label": "Option A"},
                    {"id": "b", "label": "Option B"},
                ],
            }
        ]
    }

    try:
        events = []
        started_at = time.monotonic()
        async for event in ask_question_tool.run(
            runtime=build_tool_runtime_context(call_id="test_tool_run_1381"),
            input=json.dumps(payload),
            stream=True,
            verbose=False,
        ):
            events.append(event)
        elapsed = time.monotonic() - started_at
    finally:
        ask_question_tool.timeout = original_timeout

    assert elapsed >= 0.09
    assert any(e.type == EventType.QUESTION_REQUIRED for e in events)
    assert any(e.type == EventType.QUESTION_ANSWERED for e in events)
    assert not any(e.type == EventType.ERROR for e in events)


@pytest.mark.asyncio
async def test_user_interaction_generator_timeout_resumes_after_interaction_completion():
    async def interaction_then_hangs_after_answer():
        yield Event(
            type=EventType.QUESTION_REQUIRED,
            call_id="question_call",
            content={"id": "q1", "tool_name": "ask_question"},
        )
        # This wait simulates user response time and should not consume tool timeout budget.
        await asyncio.sleep(0.1)
        yield Event(
            type=EventType.QUESTION_ANSWERED,
            call_id="question_call",
            content={"id": "q1", "tool_name": "ask_question", "answers": {"q1": "a"}},
        )
        # After interaction resolves, timeout enforcement should resume.
        await asyncio.sleep(0.2)
        yield {"status": "late"}

    tool = Tool(
        name=f"interaction_resume_timeout_{uuid.uuid4().hex}",
        description="interaction timeout resumes post-answer",
        func=interaction_then_hangs_after_answer,
    )
    tool.timeout = 0.05

    events = []
    async for event in tool.run(
        runtime=build_tool_runtime_context(call_id="test_tool_run_1420"),
        input=json.dumps({}),
        stream=False,
        verbose=False,
    ):
        events.append(event)

    assert any(e.type == EventType.QUESTION_REQUIRED for e in events)
    assert any(e.type == EventType.QUESTION_ANSWERED for e in events)
    error_events = [e for e in events if e.type == EventType.ERROR]
    assert len(error_events) == 1
    content = error_events[0].content
    assert isinstance(content, dict)
    assert content.get("error_type") == "TIMEOUT"
    assert "timed out" in str(content.get("error_message", "")).lower()


@pytest.mark.asyncio
async def test_ask_question_tool_populates_request_owner_from_request_context(
    monkeypatch: pytest.MonkeyPatch,
):
    from tools.internal import ask_question as ask_question_module

    captured_user_ids: list[str | None] = []

    class StubQuestionManager:
        def register_request(self, request):
            captured_user_ids.append(request.user_id)
            response_future = asyncio.get_running_loop().create_future()
            response_future.set_result(
                ask_question_module.QuestionResponse(
                    request_id=request.id,
                    responder="unit-test",
                    answers={"q1": "a"},
                )
            )
            return response_future

        async def cancel_request(self, _request_id: str) -> bool:
            return True

    monkeypatch.setattr(
        ask_question_module,
        "get_question_manager",
        lambda: StubQuestionManager(),
    )

    ask_question_tool = ask_question_module.ask_question.get()
    payload = {
        "questions": [
            {
                "id": "q1",
                "prompt": "Pick one",
                "options": [
                    {"id": "a", "label": "Option A"},
                    {"id": "b", "label": "Option B"},
                ],
            }
        ]
    }

    set_full_context_fixture(
        bearer_token=None,
        tenant_id="test-tenant",
        user_id=canonical_test_user_id("auth0|owner-user"),
    )
    try:
        async for _ in ask_question_tool.run(
            runtime=build_tool_runtime_context(call_id="test_tool_run_1483"),
            input=json.dumps(payload),
            stream=True,
            verbose=False,
        ):
            pass
    finally:
        clear_context()

    assert captured_user_ids == [canonical_test_user_id("auth0|owner-user")]


def test_inline_local_refs_unresolved_ref_raises_malformed_schema():
    """Unresolved $ref must fail loud — a permissive ``{"type": "object"}``
    fallback would let the LLM emit arbitrary args against a tool whose
    schema is structurally broken."""
    schema_node = {"$ref": "#/$defs/Missing"}
    with pytest.raises(MalformedSchemaError, match="Unresolved local JSON schema ref"):
        _inline_local_refs(schema_node, defs={})

    schema_with_overrides = {
        "$ref": "#/$defs/Missing",
        "description": "payload",
        "additionalProperties": False,
    }
    with pytest.raises(MalformedSchemaError, match="Unresolved local JSON schema ref"):
        _inline_local_refs(schema_with_overrides, defs={})


def test_inline_local_refs_recursive_ref_falls_back_to_object():
    """Self-referential schemas (tree-shaped filter nodes etc.) cannot be
    fully inlined for OpenAI tool schemas. The cycle terminator falls back
    to a permissive ``{"type": "object"}`` shape — pydantic still rejects
    bad payloads at the typed-parameter boundary."""
    defs = {"Node": {"type": "object", "properties": {"child": {"$ref": "#/$defs/Node"}}}}
    inlined = _inline_local_refs({"$ref": "#/$defs/Node"}, defs=defs)
    # Outer ref is resolved; the inner self-reference collapses to {"type":"object"}.
    assert inlined["type"] == "object"
    assert "$ref" not in inlined
    assert inlined["properties"]["child"] == {"type": "object"}

    # Overrides on the referencing node survive the cycle-break fallback.
    inlined_with_override = _inline_local_refs(
        {"$ref": "#/$defs/Node", "description": "tree leaf"},
        defs=defs,
        ref_stack=("Node",),
    )
    assert inlined_with_override == {"type": "object", "description": "tree leaf"}


def test_get_parameter_schema_clean_raises_malformed_schema_on_generation_failure(monkeypatch):
    def needs_query(query: str) -> str:
        return query

    model = create_model_from_signature(needs_query, "needs_query")
    assert model is not None

    def broken_json_schema(*args, **kwargs):
        raise TypeError("schema boom")

    monkeypatch.setattr(model, "model_json_schema", broken_json_schema)

    with pytest.raises(MalformedSchemaError, match="Failed to generate parameter schema.*schema boom"):
        get_parameter_schema_clean(model)


def test_get_parameter_schema_clean_rejects_empty_properties_for_model_fields(monkeypatch):
    def needs_query(query: str) -> str:
        return query

    model = create_model_from_signature(needs_query, "needs_query")
    assert model is not None

    def empty_json_schema(*args, **kwargs):
        return {"type": "object", "properties": {}, "required": []}

    monkeypatch.setattr(model, "model_json_schema", empty_json_schema)

    with pytest.raises(MalformedSchemaError, match="Generated empty parameter schema.*query"):
        get_parameter_schema_clean(model)


def test_get_parameter_schema_clean_rejects_non_dict_properties_for_model_fields(monkeypatch):
    def needs_query(query: str) -> str:
        return query

    model = create_model_from_signature(needs_query, "needs_query")
    assert model is not None

    def non_dict_json_schema(*args, **kwargs):
        return {"type": "object", "properties": [], "required": []}

    monkeypatch.setattr(model, "model_json_schema", non_dict_json_schema)

    with pytest.raises(MalformedSchemaError, match="non-object properties"):
        get_parameter_schema_clean(model)


def test_get_parameter_schema_clean_rejects_required_fields_missing_from_properties(monkeypatch):
    def needs_query(query: str) -> str:
        return query

    model = create_model_from_signature(needs_query, "needs_query")
    assert model is not None

    def mismatched_json_schema(*args, **kwargs):
        return {"type": "object", "properties": {"limit": {"type": "integer"}}, "required": ["query"]}

    monkeypatch.setattr(model, "model_json_schema", mismatched_json_schema)

    with pytest.raises(MalformedSchemaError, match="requires field\\(s\\) missing from properties: query"):
        get_parameter_schema_clean(model)


def test_get_parameter_schema_clean_rejects_required_fields_with_empty_properties(monkeypatch):
    model = create_pydantic_model("NoPublicFields")

    def mismatched_json_schema(*args, **kwargs):
        return {"type": "object", "properties": {}, "required": ["query"]}

    monkeypatch.setattr(model, "model_json_schema", mismatched_json_schema)

    with pytest.raises(MalformedSchemaError, match="requires field\\(s\\) missing from properties: query"):
        get_parameter_schema_clean(model)


@pytest.mark.parametrize("required", ["query", [1]])
def test_get_parameter_schema_clean_rejects_malformed_required_metadata(monkeypatch, required):
    def needs_query(query: str) -> str:
        return query

    model = create_model_from_signature(needs_query, "needs_query")
    assert model is not None

    def malformed_required_json_schema(*args, **kwargs):
        return {"type": "object", "properties": {"query": {"type": "string"}}, "required": required}

    monkeypatch.setattr(model, "model_json_schema", malformed_required_json_schema)

    with pytest.raises(MalformedSchemaError, match="malformed required metadata"):
        get_parameter_schema_clean(model)


@pytest.mark.asyncio
async def test_async_generator_tool_timeout_is_enforced():
    async def slow_stream():
        await asyncio.sleep(0.2)
        yield {"status": "late"}

    tool = Tool(
        name=f"slow_stream_{uuid.uuid4().hex}",
        description="slow async generator",
        func=slow_stream,
    )
    tool.timeout = 0.05

    events = []
    async for event in tool.run(
        runtime=build_tool_runtime_context(call_id="test_tool_run_1640"),
        input=json.dumps({}),
        stream=False,
        verbose=False,
    ):
        events.append(event)

    error_events = [e for e in events if e.type == EventType.ERROR]
    assert len(error_events) == 1
    content = error_events[0].content
    assert isinstance(content, dict)
    assert content.get("error_type") == "TIMEOUT"
    assert "timed out" in str(content.get("error_message", "")).lower()


@pytest.mark.asyncio
async def test_async_generator_uses_remaining_timeout_after_execution_phase():
    async def staged_stream():
        await asyncio.sleep(0.03)

        async def _stream():
            await asyncio.sleep(0.05)
            yield {"status": "late"}

        return _stream()

    tool = Tool(
        name=f"staged_stream_{uuid.uuid4().hex}",
        description="async generator with delayed setup and delayed first chunk",
        func=staged_stream,
    )
    tool.timeout = 0.07

    events = []
    async for event in tool.run(
        runtime=build_tool_runtime_context(call_id="test_tool_run_1670"),
        input=json.dumps({}),
        stream=False,
        verbose=False,
    ):
        events.append(event)

    # Execution phase consumed part of the timeout budget, so stream consumption
    # should use only the remaining time and fail before yielding a delta.
    assert not any(e.type == EventType.DELTA for e in events)
    error_events = [e for e in events if e.type == EventType.ERROR]
    assert len(error_events) == 1
    content = error_events[0].content
    assert isinstance(content, dict)
    assert content.get("error_type") == "TIMEOUT"
    assert "timed out" in str(content.get("error_message", "")).lower()


def test_create_model_from_signature_silences_basemodel_field_shadow_warning():
    """Tools whose parameter names collide with BaseModel attributes
    (e.g. `schema`) should not emit the cosmetic Pydantic UserWarning."""

    def fetch_table(schema: str, table: str) -> dict:
        return {"schema": schema, "table": table}

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        model = create_model_from_signature(fetch_table, "fetch_table")

    assert model is not None
    shadow_warnings = [w for w in caught if 'shadows an attribute in parent "BaseModel"' in str(w.message)]
    assert shadow_warnings == [], (
        f"Expected no BaseModel shadow warnings, got: {[str(w.message) for w in shadow_warnings]}"
    )
