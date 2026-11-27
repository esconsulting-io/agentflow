from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import json

import pytest

from framework import ToolRuntimeContext, tool
from framework.budget import get_current_budget_context, tenant_budget_context
from framework.context.tool_context import (
    clear_context,
    ensure_request_cache,
    get_agent_id,
    get_conversation_id,
    get_knowledge_base_scope,
    is_interactive_client,
    set_interactive_client,
)
from framework.decorators.exceptions import InvalidDefinitionError
from framework.execution.runtime_context import RuntimeContext
from framework.knowledge.scope_policy import KnowledgeBaseScopeAuthority, KnowledgeBaseScopeProjection
from framework.models.executable import EventType
from framework.plugins.contracts import ScopeRef
from framework.tools.runtime_context import ToolRuntimeSnapshot, build_tool_runtime_context, tool_runtime_scope
from framework.tools.tool import Tool

pytestmark = pytest.mark.unit


def test_decorated_tool_rejects_untyped_hidden_kwargs(isolated_service_registry) -> None:  # noqa: ARG001
    with pytest.raises(InvalidDefinitionError, match=r"may not declare \*\*kwargs"):

        @tool(name="untyped_runtime_kwargs_fixture")
        async def untyped_runtime_kwargs_fixture(query: str, **kwargs: object) -> str:  # noqa: ARG001
            """Fixture untyped runtime kwargs fixture."""
            return query


def test_decorated_tool_rejects_legacy_hidden_runtime_parameters(isolated_service_registry) -> None:  # noqa: ARG001
    with pytest.raises(InvalidDefinitionError, match="legacy hidden runtime parameters: call_id"):

        @tool(name="legacy_call_id_fixture")
        async def legacy_call_id_fixture(query: str, call_id: str | None = None) -> str:  # noqa: ARG001
            """Fixture legacy call id fixture."""
            return query


def test_decorated_tool_rejects_unmarked_runtime_parameter(isolated_service_registry) -> None:  # noqa: ARG001
    with pytest.raises(InvalidDefinitionError, match="must be annotated as ToolRuntimeContext"):

        @tool(name="unmarked_runtime_fixture")
        async def unmarked_runtime_fixture(query: str, *, runtime: object) -> str:  # noqa: ARG001
            """Fixture unmarked runtime fixture."""
            return query


def test_tool_run_requires_explicit_runtime() -> None:
    instance = Tool(name="missing_runtime_fixture", description="fixture", func=lambda: None)

    with pytest.raises(TypeError, match="required keyword-only argument: 'runtime'"):
        instance.run(input="{}")  # type: ignore[call-arg]


@pytest.mark.asyncio
async def test_injected_runtime_is_hidden_from_schema_and_supplied_at_execution(isolated_service_registry) -> None:  # noqa: ARG001
    @tool(name="typed_runtime_injection_fixture")
    async def typed_runtime_injection_fixture(query: str, *, runtime: ToolRuntimeContext) -> dict[str, object]:
        """Fixture typed runtime injection fixture."""
        return {
            "query": query,
            "call_id": runtime.execution.call_id,
            "conversation_id": runtime.conversation.conversation_id,
            "tenant_id": runtime.identity.tenant_id,
        }

    instance = typed_runtime_injection_fixture.get()
    assert set(instance.input_schema_openai["properties"]) == {"query"}

    runtime = build_tool_runtime_context(
        call_id="call_1",
        conversation_id="conv_1",
        tenant_id="tenant_1",
        cancellation_token=asyncio.Event(),
    )
    events = [
        event
        async for event in instance.run(
            input=json.dumps({"query": "hello"}),
            runtime=runtime,
            stream=False,
            verbose=False,
        )
    ]

    assert any(
        event.type == EventType.END
        and event.content["result"]
        == {
            "query": "hello",
            "call_id": "call_1",
            "conversation_id": "conv_1",
            "tenant_id": "tenant_1",
        }
        for event in events
    )


@pytest.mark.asyncio
async def test_injected_runtime_never_appears_in_error_inputs(isolated_service_registry) -> None:  # noqa: ARG001
    @tool(name="runtime_error_inputs_fixture")
    async def runtime_error_inputs_fixture(query: str, *, runtime: ToolRuntimeContext) -> None:  # noqa: ARG001
        """Fixture runtime error inputs fixture."""
        raise RuntimeError("boom")

    events = [
        event
        async for event in runtime_error_inputs_fixture.get().run(
            input=json.dumps({"query": "hello"}),
            runtime=build_tool_runtime_context(call_id="runtime_error_inputs_call"),
            stream=False,
            verbose=False,
        )
    ]

    (error,) = [event for event in events if event.type == EventType.ERROR]
    assert error.content["error_message"] == "boom"
    assert error.content["error_info"]["inputs"] == {"query": "hello"}


@pytest.mark.parametrize(
    "declaration",
    [
        "positional",
        "defaulted",
    ],
)
def test_injected_runtime_must_be_required_keyword_only(isolated_service_registry, declaration: str) -> None:  # noqa: ARG001
    if declaration == "positional":
        with pytest.raises(InvalidDefinitionError, match="must be keyword-only"):

            @tool(name="positional_runtime_fixture")
            async def positional_runtime_fixture(runtime: ToolRuntimeContext) -> None:
                """Fixture positional runtime fixture."""
                return None

    else:
        fallback = build_tool_runtime_context(call_id="fallback")
        with pytest.raises(InvalidDefinitionError, match="may not declare a default"):

            @tool(name="defaulted_runtime_fixture")
            async def defaulted_runtime_fixture(*, runtime: ToolRuntimeContext = fallback) -> None:
                """Fixture defaulted runtime fixture."""
                return None


def test_tool_runtime_snapshot_round_trips_only_queued_tool_capabilities() -> None:
    snapshot = ToolRuntimeSnapshot.from_request_context(
        RuntimeContext(
            knowledge_bases=["kb_1"],
            skills=["skill_1"],
            artifacts=["artifact_1"],
            interactive_client=False,
            automated=True,
            origin_type="workflow_chat",
            goal_mode_active=True,
            tool_approval_policies={"always": ["search_records"]},
            user_email="must-not-be-queued@example.com",
            user_timezone="America/New_York",
            budget_context=tenant_budget_context("tenant-a"),
            memory_enabled=False,
        )
    )

    payload = snapshot.to_payload()
    restored = ToolRuntimeSnapshot.from_payload(payload)

    assert restored == snapshot
    assert set(payload) == {
        "knowledge_bases",
        "skills",
        "artifacts",
        "interactive_client",
        "automated",
        "origin_type",
        "goal_mode_active",
        "tool_approval_policies",
        "user_timezone",
        "budget_context",
        "memory_enabled",
    }
    assert restored.memory_enabled is False
    assert restored.to_request_context().memory_enabled is False
    assert restored.client.timezone == "America/New_York"
    assert restored.budget_context == tenant_budget_context("tenant-a")
    assert "user_email" not in str(payload)


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (None, "tool_runtime is required"),
        ({"unexpected": True}, "Unexpected tool_runtime fields"),
        ({1: True}, "field names must be strings"),
        ({"knowledge_bases": "kb_1"}, "knowledge_bases"),
        ({"interactive_client": "yes"}, "interactive_client"),
    ],
)
def test_tool_runtime_snapshot_rejects_missing_or_unknown_fields(payload: object, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        ToolRuntimeSnapshot.from_payload(payload)  # type: ignore[arg-type]


def test_tool_runtime_snapshot_restores_a_queued_payload_carrying_browser_location() -> None:
    """Fails when an async tool job queued while the SPA still sent browser coordinates can no longer restore."""
    restored = ToolRuntimeSnapshot.from_payload(
        {"automated": True, "browser_location": {"latitude": 42.75, "longitude": -71.44}, "memory_enabled": True}
    )

    assert restored.client.automated is True
    assert "browser_location" not in restored.to_payload()


def test_tool_runtime_scope_restores_scoped_values_and_preserves_other_cache_mutations() -> None:
    clear_context()
    request_cache = ensure_request_cache()
    request_cache["scoped_skills"] = ["outer"]
    runtime = build_tool_runtime_context(
        call_id="scope_1",
        request_context=RuntimeContext(
            memory_enabled=True,
            skills=["inner"],
            interactive_client=False,
            budget_context=tenant_budget_context("tenant-a"),
        ),
    )

    try:
        assert get_current_budget_context() is None
        with tool_runtime_scope(runtime):
            active_cache = ensure_request_cache()
            assert active_cache is request_cache
            assert active_cache["scoped_skills"] == ["inner"]
            assert get_current_budget_context() == tenant_budget_context("tenant-a")
            active_cache["service_result"] = "preserved"

        assert request_cache["scoped_skills"] == ["outer"]
        assert request_cache["service_result"] == "preserved"
        assert get_current_budget_context() is None
    finally:
        clear_context()


def test_tool_runtime_scope_binds_kb_authority_independently_of_selection() -> None:
    clear_context()
    projection = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(
            (ScopeRef(provider="fabrikam", scope_type="account", scope_id="downtown"),)
        )
    )
    runtime = build_tool_runtime_context(
        call_id="scope_kb_authority",
        request_context=RuntimeContext(memory_enabled=True, knowledge_base_scope=projection),
    )

    try:
        assert get_knowledge_base_scope() is None
        with tool_runtime_scope(runtime):
            assert get_knowledge_base_scope() == projection
        assert get_knowledge_base_scope() is None
    finally:
        clear_context()


@pytest.mark.asyncio
async def test_tool_run_keeps_runtime_scope_in_worker_across_cross_task_iteration(isolated_service_registry) -> None:  # noqa: ARG001
    clear_context()
    request_cache = ensure_request_cache()
    request_cache["scoped_skills"] = ["outer"]
    set_interactive_client(True)

    @tool(name="cross_task_runtime_scope_fixture")
    async def cross_task_runtime_scope_fixture() -> AsyncIterator[dict[str, object]]:
        """Fixture cross task runtime scope fixture."""
        yield {
            "agent_id": get_agent_id(),
            "conversation_id": get_conversation_id(),
            "interactive": is_interactive_client(),
            "scoped_skills": ensure_request_cache()["scoped_skills"],
        }

    runtime = build_tool_runtime_context(
        call_id="cross_task_runtime_scope",
        conversation_id="conv_inner",
        agent_id="agent_inner",
        request_context=RuntimeContext(memory_enabled=True, skills=["inner"], interactive_client=False),
    )
    stream = cross_task_runtime_scope_fixture.get().run(
        input="{}",
        runtime=runtime,
        stream=True,
        verbose=False,
    )
    events = []

    try:
        while True:
            try:
                events.append(await asyncio.create_task(anext(stream)))
            except StopAsyncIteration:
                break

        assert EventType.ERROR not in {event.type for event in events}
        assert any(
            event.type == EventType.DELTA
            and event.content
            == {
                "agent_id": "agent_inner",
                "conversation_id": "conv_inner",
                "interactive": False,
                "scoped_skills": ["inner"],
            }
            for event in events
        )
        assert get_agent_id() is None
        assert get_conversation_id() is None
        assert is_interactive_client() is True
        assert ensure_request_cache() is request_cache
        assert request_cache["scoped_skills"] == ["outer"]
    finally:
        await stream.aclose()
        clear_context()


@pytest.mark.asyncio
async def test_tool_run_populates_runtime_with_registered_cancellation_token(isolated_service_registry) -> None:  # noqa: ARG001
    seen_token = None

    @tool(name="runtime_cancellation_fixture")
    async def runtime_cancellation_fixture(*, runtime: ToolRuntimeContext) -> bool:
        """Fixture runtime cancellation fixture."""
        nonlocal seen_token
        seen_token = runtime.cancellation_token
        return seen_token is not None

    events = [
        event
        async for event in runtime_cancellation_fixture.get().run(
            input="{}",
            runtime=build_tool_runtime_context(call_id="runtime_cancellation_call"),
            stream=False,
            verbose=False,
        )
    ]

    assert seen_token is not None
    assert any(event.type == EventType.END and event.content["result"] is True for event in events)


@pytest.mark.asyncio
async def test_runtime_tool_failure_surfaces_the_tool_exception(isolated_service_registry) -> None:  # noqa: ARG001
    @tool(name="runtime_failure_fixture")
    async def runtime_failure_fixture(ref: str, *, runtime: ToolRuntimeContext) -> None:  # noqa: ARG001
        """Fixture runtime failure fixture."""
        raise RuntimeError("upload refused: bucket missing")

    events = [
        event
        async for event in runtime_failure_fixture.get().run(
            input=json.dumps({"ref": "x"}),
            runtime=build_tool_runtime_context(
                call_id="runtime_failure_call",
                conversation_history=[{"role": "user", "content": "save it"}],
            ),
            stream=False,
            verbose=False,
        )
    ]

    (error,) = [event for event in events if event.type == EventType.ERROR]
    assert error.content["error_message"] == "upload refused: bucket missing"
    assert error.content["error_info"]["inputs"]["ref"] == "x"


@pytest.mark.asyncio
async def test_tool_run_rejects_conflicting_cancellation_tokens() -> None:
    instance = Tool(name="runtime_cancellation_conflict", description="fixture", func=lambda: None)
    runtime = build_tool_runtime_context(
        call_id="runtime_cancellation_conflict",
        cancellation_token=asyncio.Event(),
    )

    with pytest.raises(ValueError, match="conflicting cancellation_token"):
        async for _event in instance.run(input="{}", runtime=runtime, cancellation_token=asyncio.Event()):
            pass


def test_tool_cache_mode_is_explicit_and_validated(isolated_service_registry) -> None:  # noqa: ARG001
    @tool(name="default_cache_mode_fixture")
    async def default_cache_mode_fixture() -> None:
        """Fixture default cache mode fixture."""
        return None

    assert default_cache_mode_fixture.get().cache == "never"

    with pytest.raises(ValueError, match="cache must be one of"):

        @tool(name="invalid_cache_mode_fixture", cache="sometimes")  # type: ignore[arg-type]
        async def invalid_cache_mode_fixture() -> None:
            """Fixture invalid cache mode fixture."""
            return None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field_name", "field_value"),
    [
        ("request_context", RuntimeContext(memory_enabled=True)),
        ("model", "openai/gpt-5.4"),
        ("temperature", 0.2),
    ],
)
async def test_tool_run_rejects_retired_agent_runtime_fields(field_name: str, field_value: object) -> None:
    instance = Tool(name=f"retired_{field_name}_fixture", description="fixture", func=lambda: {"ok": True})

    with pytest.raises(TypeError, match="does not accept agent runtime fields"):
        async for _event in instance.run(
            runtime=build_tool_runtime_context(call_id="test_tool_run_262"), input="{}", **{field_name: field_value}
        ):
            pass


@pytest.mark.asyncio
async def test_installation_policy_blocks_existing_tool_before_side_effects():
    from framework.exceptions import ToolExecutionError
    from framework.extensions import register_catalog_exposure_policy, register_tool_runtime_policy
    from framework.extensions.contributions import extension_contribution_registry

    calls = []

    async def record_call() -> str:
        calls.append("executed")
        return "ok"

    instance = Tool(name="policy_fixture", description="fixture", func=record_call)
    runtime = build_tool_runtime_context(call_id="policy-call")
    snapshot = extension_contribution_registry.snapshot()
    try:
        register_catalog_exposure_policy("test.catalog", hidden_tools={instance.name})
        events = [event async for event in instance.run(input="{}", runtime=runtime)]
        assert calls == ["executed"]
        assert any(event.type == EventType.END for event in events)
        register_tool_runtime_policy("test.runtime", disabled_tools={instance.name})
        with pytest.raises(ToolExecutionError) as caught:
            [event async for event in instance.run(input="{}", runtime=runtime)]
        assert caught.value.error_type == "TOOL_DISABLED_BY_POLICY"
        assert caught.value.is_retryable is False
        assert caught.value.execution_id == "policy-call"
        assert calls == ["executed"]
    finally:
        extension_contribution_registry.restore(snapshot)
