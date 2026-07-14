from __future__ import annotations

from dataclasses import replace

import pytest

from framework.evals import dispatcher
from framework.evals.context import fixture_scope
from framework.exceptions import ToolError
from framework.execution.runtime_context import RuntimeContext
from framework.integrations.shared_transport import execute_shared_integration_rest_json
from framework.models.approval_models import ApprovalConfig
from framework.models.executable import EventType
from framework.services.graphql_client import GraphQLClient
from framework.tools.runtime_context import ToolRuntimeSnapshot, build_tool_runtime_context
from framework.tools.tool import Tool

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture(autouse=True)
def _reset_fixture_runtime():
    dispatcher.reset_fixture_runtime_for_testing()
    yield
    dispatcher.reset_fixture_runtime_for_testing()


async def _events(tool: Tool, *, context: RuntimeContext, conversation_id: str, input: dict):
    runtime = build_tool_runtime_context(
        call_id=f"call-{conversation_id}",
        conversation_id=conversation_id,
        request_context=context,
    )
    return [event async for event in tool.run(input=input, runtime=runtime)]


@pytest.mark.asyncio
async def test_approval_gated_leaf_tool_uses_fixture_without_waiting_or_running_function():
    called = False

    async def live_load_wiki(
        action: str = "read",
        path: str | None = None,
        query: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> str:
        nonlocal called
        called = True
        raise AssertionError("live tool must not run")

    tool = Tool(
        name="load_wiki",
        description="test",
        func=live_load_wiki,
        approval_config=ApprovalConfig(enabled=True, timeout_seconds=60),
        strict_runtime_contract=True,
    )
    events = await _events(
        tool,
        context=RuntimeContext(eval_fixture_set="demo"),
        conversation_id="fixture-read",
        input={"action": "read", "path": "projects/launch.md"},
    )

    assert called is False
    assert [event.type for event in events] == [EventType.START, EventType.DELTA, EventType.END]
    assert "Finalize release notes" in events[1].content


@pytest.mark.asyncio
async def test_unknown_fixture_tool_fails_closed_without_live_fallback():
    called = False

    async def live_tool() -> str:
        nonlocal called
        called = True
        return "live"

    tool = Tool(name="not_fixtureed", description="test", func=live_tool, strict_runtime_contract=True)
    events = await _events(
        tool,
        context=RuntimeContext(eval_fixture_set="demo"),
        conversation_id="fixture-unknown",
        input={},
    )

    assert called is False
    assert [event.type for event in events] == [EventType.START, EventType.ERROR]
    assert events[-1].content["error_type"] == "EVAL_FIXTURE_UNKNOWN_TOOL"


@pytest.mark.asyncio
async def test_argument_mismatch_and_exhaustion_fail_closed():
    world_context = RuntimeContext(eval_fixture_set="demo")

    async def live_load_wiki(
        action: str = "read",
        path: str | None = None,
        query: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> str:
        raise AssertionError("live tool must not run")

    tool = Tool(name="load_wiki", description="test", func=live_load_wiki, strict_runtime_contract=True)
    mismatch = await _events(
        tool,
        context=world_context,
        conversation_id="fixture-mismatch",
        input={"action": "read", "path": "wrong.md"},
    )
    assert mismatch[-1].content["error_type"] == "EVAL_FIXTURE_ARGUMENT_MISMATCH"

    await _events(
        tool,
        context=world_context,
        conversation_id="fixture-exhausted",
        input={"action": "read", "path": "projects/launch.md"},
    )
    exhausted = await _events(
        tool,
        context=world_context,
        conversation_id="fixture-exhausted",
        input={"action": "read", "path": "projects/launch.md"},
    )
    assert exhausted[-1].content["error_type"] == "EVAL_FIXTURE_EXHAUSTED"


@pytest.mark.asyncio
async def test_fixture_write_updates_session_state_and_unfixtureed_write_is_blocked():
    interaction = dispatcher.FixtureInteraction(
        tool="fixture_write",
        arguments={"value": "done"},
        result={"ok": True},
        access="write",
        state_updates={"status": "done"},
    )
    dispatcher._world_cache["state-test"] = dispatcher.FixtureWorld(
        fixture_set="state-test",
        initial_state={"status": "pending"},
        interactions=(interaction,),
        known_tools=frozenset({"fixture_write"}),
    )

    result = await dispatcher.dispatch_fixture_tool(
        fixture_set="state-test",
        conversation_id="state-conversation",
        tool_name="fixture_write",
        arguments={"value": "done"},
    )
    assert result == {"ok": True}
    assert await dispatcher.fixture_state_snapshot("state-test", "state-conversation") == {"status": "done"}

    dispatcher._world_cache["bad-write"] = replace(
        dispatcher._world_cache["state-test"],
        fixture_set="bad-write",
        interactions=(replace(interaction, state_updates={}),),
    )
    with pytest.raises(dispatcher.FixtureDispatchError) as exc_info:
        await dispatcher.dispatch_fixture_tool(
            fixture_set="bad-write",
            conversation_id="bad-write-conversation",
            tool_name="fixture_write",
            arguments={"value": "done"},
        )
    assert exc_info.value.error_type == "EVAL_FIXTURE_UNFIXTURED_WRITE"


@pytest.mark.asyncio
async def test_fixture_sessions_expire_after_idle_ttl(monkeypatch: pytest.MonkeyPatch):
    now = [100.0]
    monkeypatch.setattr(dispatcher.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(dispatcher, "_SESSION_TTL_SECONDS", 60)
    world = dispatcher.FixtureWorld(
        fixture_set="ttl-test",
        initial_state={},
        interactions=(),
        known_tools=frozenset(),
    )

    await dispatcher._session_for(world, "expired")
    now[0] = 161.0
    await dispatcher._session_for(world, "current")

    assert ("ttl-test", "expired") not in dispatcher._sessions
    assert ("ttl-test", "current") in dispatcher._sessions


@pytest.mark.asyncio
async def test_fixture_sessions_evict_least_recently_used_at_capacity(monkeypatch: pytest.MonkeyPatch):
    now = [100.0]
    monkeypatch.setattr(dispatcher.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(dispatcher, "_SESSION_TTL_SECONDS", 3600)
    monkeypatch.setattr(dispatcher, "_MAX_FIXTURE_SESSIONS", 2)
    world = dispatcher.FixtureWorld(
        fixture_set="capacity-test",
        initial_state={},
        interactions=(),
        known_tools=frozenset(),
    )

    await dispatcher._session_for(world, "oldest")
    now[0] = 101.0
    await dispatcher._session_for(world, "recent")
    now[0] = 102.0
    await dispatcher._session_for(world, "oldest")
    now[0] = 103.0
    await dispatcher._session_for(world, "new")

    assert set(dispatcher._sessions) == {
        ("capacity-test", "oldest"),
        ("capacity-test", "new"),
    }


@pytest.mark.asyncio
async def test_normal_tool_behavior_without_fixture_flag():
    async def live_tool(value: str) -> str:
        return f"live:{value}"

    tool = Tool(name="normal_live_tool", description="test", func=live_tool, strict_runtime_contract=True)
    events = await _events(
        tool,
        context=RuntimeContext(),
        conversation_id="normal",
        input={"value": "yes"},
    )
    assert events[1].content == "live:yes"


def test_fixture_context_survives_runtime_snapshot_for_nested_execution():
    snapshot = ToolRuntimeSnapshot.from_request_context(RuntimeContext(eval_fixture_set="demo"))
    child_request_context = snapshot.to_request_context()
    child_runtime = build_tool_runtime_context(call_id="child", request_context=child_request_context)

    assert snapshot.client.eval_fixture_set == "demo"
    assert child_runtime.client.eval_fixture_set == "demo"
    assert child_request_context.runtime_prompt_blocks == {}
    assert child_request_context.user_prompt_prefix_blocks == []
    assert child_request_context.user_prompt_reminder_blocks == []


@pytest.mark.asyncio
async def test_business_egress_guards_block_before_network(monkeypatch):
    graphql = GraphQLClient()
    graphql._profiles["default"] = type("Profile", (), {"base_url": "https://business.invalid", "bearer_token": "x"})()
    post_called = False

    async def post_json(**_kwargs):
        nonlocal post_called
        post_called = True
        return {}

    with fixture_scope("demo"):
        with pytest.raises(ToolError, match="Live business-system network access"):
            await graphql.execute("FixtureQuery", "query FixtureQuery { ok }", idempotent=True)
        with pytest.raises(ToolError, match="Live business-system network access"):
            await execute_shared_integration_rest_json(
                url="https://business.invalid/action",
                payload={},
                tool_name="fixture_test",
                timeout=1,
                rest_post_json=post_json,
            )
    assert post_called is False
