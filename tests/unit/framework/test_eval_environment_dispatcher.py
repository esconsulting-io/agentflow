from __future__ import annotations

from dataclasses import replace
import importlib
import json

import pytest

from framework.evals import dispatcher
from framework.evals.builtin_environments import register_builtin_eval_environments
from framework.evals.context import eval_environment_scope
from framework.exceptions import ToolError
from framework.execution.runtime_context import RuntimeContext
from framework.integrations.shared_transport import execute_shared_integration_rest_json
from framework.models.approval_models import ApprovalConfig
from framework.models.executable import EventType
from framework.registry import tool_registry
from framework.tools.runtime_context import ToolRuntimeSnapshot, build_tool_runtime_context
from framework.tools.tool import Tool
from tests.unit.framework.eval_environment_test_support import (
    install_in_memory_eval_environment_dispatcher,
    register_test_eval_environment,
)
from tools.goals import GOAL_STATE_TOOL_NAMES

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture(autouse=True)
def _reset_environment_runtime(monkeypatch: pytest.MonkeyPatch):
    dispatcher.reset_eval_environment_runtime_for_testing()
    # Tests that hand-build an EvalEnvironment skip _load_environment, which is
    # what registers the builtin key resolvers they depend on.
    register_builtin_eval_environments()
    install_in_memory_eval_environment_dispatcher(monkeypatch)
    yield
    dispatcher.reset_eval_environment_runtime_for_testing()


def test_environment_initial_state_value_returns_only_an_independent_catalog_snapshot():
    catalog = dispatcher.get_eval_environment_initial_state_value("generic", "knowledge_bases")
    assert isinstance(catalog, list)

    catalog.clear()

    unchanged = dispatcher.get_eval_environment_initial_state_value("generic", "knowledge_bases")
    assert isinstance(unchanged, list)
    assert unchanged


def test_goal_state_tool_classification_is_explicit_and_complete():
    assert {
        "start_goal",
        "update_goal",
        "update_goal_criteria",
        "update_goal_journal",
        "checkpoint_goal",
        "complete_goal",
        "cancel_wait",
        "reopen_goal",
        "delay",
        "wait_until",
        "wait_for_any",
        "create_artifact_for_review",
        "wait_for_artifact_response",
        "search_workflow_events",
    } == GOAL_STATE_TOOL_NAMES


def test_environment_interactions_use_data_updates_not_legacy_state_updates():
    with pytest.raises(ValueError, match="invalid shape"):
        dispatcher._parse_interaction(
            0,
            {
                "tool": "write_data",
                "arguments": {},
                "result": {"ok": True},
                "access": "write",
                "state_updates": {"status": "done"},
            },
        )

    interaction = dispatcher._parse_interaction(
        0,
        {
            "tool": "write_data",
            "arguments": {},
            "result": {"ok": True},
            "access": "write",
            "data_updates": {"status": "done"},
        },
    )
    assert interaction.data_updates == {"status": "done"}


def test_environment_rejects_non_boolean_default_marker():
    with pytest.raises(ValueError, match="default markers must be booleans"):
        dispatcher._parse_interaction(
            0,
            {
                "tool": "search_records",
                "arguments": {},
                "result": [],
                "access": "read",
                "is_default": "false",
            },
        )


def test_environment_rejects_boolean_format_version(tmp_path, monkeypatch):
    environment_name = "strict_version_test"
    environment_dir = tmp_path / environment_name
    environment_dir.mkdir()
    (environment_dir / "ENVIRONMENT.json").write_text(
        json.dumps(
            {
                "format_version": True,
                "eval_environment": environment_name,
                "initial_state": {},
                "interactions": [],
            }
        ),
        encoding="utf-8",
    )
    register_test_eval_environment(monkeypatch, environment_dir)

    with pytest.raises(ValueError, match="unsupported format_version True"):
        dispatcher._load_environment(environment_name)


def _write_environment(root, name: str, *, live_tools: list[str], interactions: list[dict]) -> None:
    environment_dir = root / name
    environment_dir.mkdir()
    (environment_dir / "ENVIRONMENT.json").write_text(
        json.dumps(
            {
                "format_version": 2,
                "eval_environment": name,
                "live_tools": live_tools,
                "initial_state": {},
                "interactions": interactions,
            }
        ),
        encoding="utf-8",
    )


def test_environment_declares_live_tools_and_no_match_results_exactly(tmp_path, monkeypatch):
    """Fails when the allowlist is not read from the file, a write can answer 'nothing matched', or a tool is both
    mocked and allowed live."""
    empty_search = {"tool": "search_web", "arguments": {}, "result": {"results": []}, "access": "read"}
    _write_environment(
        tmp_path, "declared", live_tools=["planning"], interactions=[{**empty_search, "no_match": "empty"}]
    )
    _write_environment(
        tmp_path,
        "write_no_match",
        live_tools=[],
        interactions=[{"tool": "send_email", "arguments": {}, "result": {}, "access": "write", "no_match": "empty"}],
    )
    _write_environment(tmp_path, "mocked_and_live", live_tools=["search_web"], interactions=[empty_search])
    for name in ("declared", "write_no_match", "mocked_and_live"):
        register_test_eval_environment(monkeypatch, tmp_path / name)

    assert dispatcher.eval_environment_live_tools("declared") == ["planning"]
    for name in ("write_no_match", "mocked_and_live"):
        with pytest.raises(ValueError):
            dispatcher._load_environment(name)


async def _events(tool: Tool, *, context: RuntimeContext, conversation_id: str, input: dict):
    runtime = build_tool_runtime_context(
        call_id=f"call-{conversation_id}",
        conversation_id=conversation_id,
        request_context=context,
    )
    return [event async for event in tool.run(input=input, runtime=runtime)]


@pytest.mark.asyncio
async def test_approval_gated_leaf_tool_uses_environment_without_waiting_or_running_function():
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
        context=RuntimeContext(eval_environment="demo"),
        conversation_id="environment-read",
        input={"action": "read", "path": "projects/launch.md"},
    )

    assert called is False
    assert [event.type for event in events] == [EventType.START, EventType.DELTA, EventType.END]
    assert "Finalize release notes" in events[1].content


@pytest.mark.asyncio
async def test_tool_absent_from_environment_runs_live_implementation():
    called = False

    async def live_tool() -> str:
        nonlocal called
        called = True
        return "live"

    tool = Tool(name="search_records", description="test", func=live_tool, strict_runtime_contract=True)
    events = await _events(
        tool,
        context=RuntimeContext(eval_environment="demo"),
        conversation_id="environment-unmocked-tool",
        input={},
    )

    assert called is True
    assert [event.type for event in events] == [EventType.START, EventType.DELTA, EventType.END]
    assert events[1].content == "live"


@pytest.mark.asyncio
async def test_goal_state_tool_executes_real_implementation_in_environment_eval():
    called = False

    async def live_delay() -> dict[str, bool]:
        nonlocal called
        called = True
        return {"waiting": True}

    tool = Tool(name="delay", description="test", func=live_delay, strict_runtime_contract=True)
    events = await _events(
        tool,
        context=RuntimeContext(eval_environment="generic"),
        conversation_id="environment-goal-delay",
        input={},
    )

    assert called is True
    assert events[1].content == {"waiting": True}


@pytest.mark.asyncio
async def test_argument_mismatch_and_exhaustion_fail_closed():
    environment_context = RuntimeContext(eval_environment="demo")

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
        context=environment_context,
        conversation_id="environment-mismatch",
        input={"action": "read", "path": "wrong.md"},
    )
    assert mismatch[-1].content["error_type"] == "EVAL_ENVIRONMENT_ARGUMENT_MISMATCH"

    dispatcher._environment_cache["ordered-test"] = dispatcher.EvalEnvironment(
        eval_environment="ordered-test",
        format_version=1,
        initial_state={},
        interactions=(dispatcher.EvalInteraction(tool="read_status", arguments={}, result="ok", access="read"),),
        known_tools=frozenset({"read_status"}),
    )
    ordered_call = {
        "eval_environment": "ordered-test",
        "conversation_id": "environment-exhausted",
        "tool_name": "read_status",
        "arguments": {},
    }
    assert await dispatcher.dispatch_eval_environment_tool(**ordered_call) == "ok"
    with pytest.raises(dispatcher.EvalEnvironmentDispatchError) as exhausted:
        await dispatcher.dispatch_eval_environment_tool(**ordered_call)
    assert exhausted.value.error_type == "EVAL_ENVIRONMENT_EXHAUSTED"


@pytest.mark.asyncio
async def test_mocked_load_wiki_returns_the_live_validation_error_then_matches_the_corrected_call():
    """Run eval_444f64fceabc420d8df77b46: GPT-5.4-mini read a page with query/cursor set to "." and "/".

    The live tool rejects those arguments; the mock answered with an opaque environment mismatch instead, so the
    model never learned the fix and gave up. The mock must reject them with the live tool's own error.
    """
    importlib.import_module("tools.wiki.wiki_tools")
    load_wiki = tool_registry.get_tool("load_wiki")
    assert load_wiki is not None

    for call, error_type in (
        ({"action": "read", "path": "projects/launch.md", "query": ".", "cursor": "."}, "ToolValidationError"),
        ({"action": "read", "path": "projects/launch.md", "cursor": "/"}, "ToolValidationError"),
        ({"action": "read", "path": "projects/launch.txt"}, "VALIDATION_ERROR"),
        ({"action": "read", "path": "projects/launch.md", "offset": 1}, "VALIDATION_ERROR"),
    ):
        live = await _events(load_wiki, context=RuntimeContext(), conversation_id="wiki-call", input=call)
        mocked = await _events(
            load_wiki,
            context=RuntimeContext(eval_environment="demo"),
            conversation_id="wiki-call",
            input=call,
        )
        assert live[-1].content["error_type"] == error_type
        assert mocked[-1].content == live[-1].content

    corrected = await _events(
        load_wiki,
        context=RuntimeContext(eval_environment="demo"),
        conversation_id="wiki-call",
        input={"action": "read", "path": "projects/launch.md", "query": None, "cursor": None},
    )
    assert corrected[1].content == dispatcher._load_environment("demo").interactions[0].result


@pytest.mark.asyncio
async def test_environment_write_updates_session_state_and_unsupported_write_is_blocked():
    interaction = dispatcher.EvalInteraction(
        tool="environment_write",
        arguments={"value": "done"},
        result={"ok": True},
        access="write",
        data_updates={"status": "done"},
    )
    dispatcher._environment_cache["state-test"] = dispatcher.EvalEnvironment(
        eval_environment="state-test",
        format_version=1,
        initial_state={"status": "pending"},
        interactions=(interaction,),
        known_tools=frozenset({"environment_write"}),
    )

    result = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="state-test",
        conversation_id="state-conversation",
        tool_name="environment_write",
        arguments={"value": "done"},
    )
    assert result == {"ok": True}
    assert await dispatcher.eval_environment_state_snapshot("state-test", "state-conversation") == {"status": "done"}

    dispatcher._environment_cache["bad-write"] = replace(
        dispatcher._environment_cache["state-test"],
        eval_environment="bad-write",
        interactions=(replace(interaction, data_updates={}),),
    )
    with pytest.raises(dispatcher.EvalEnvironmentDispatchError) as exc_info:
        await dispatcher.dispatch_eval_environment_tool(
            eval_environment="bad-write",
            conversation_id="bad-write-conversation",
            tool_name="environment_write",
            arguments={"value": "done"},
        )
    assert exc_info.value.error_type == "EVAL_ENVIRONMENT_UNSUPPORTED_WRITE"


@pytest.mark.asyncio
async def test_lookup_environment_matches_by_default_and_query():
    contacts_default = dispatcher.EvalInteraction(
        tool="search_records",
        arguments={},
        result={"records": [], "count": 0},
        access="read",
        match_arguments={"objects": ["contacts"]},
        is_default=True,
    )
    accounts_default = dispatcher.EvalInteraction(
        tool="search_records",
        arguments={"_default": True},
        result={"records": [], "count": 0},
        access="read",
        match_arguments={"objects": ["accounts"]},
        is_default=True,
    )
    specific = dispatcher.EvalInteraction(
        tool="search_records",
        arguments={"query": "Acme Corp", "objects": ["accounts"], "limit": 10},
        result={"records": [{"id": "acc-1", "display_name": "Acme Corp"}], "count": 1},
        access="read",
        match_query_contains="acme",
        match_arguments={"objects": ["accounts"]},
    )
    dispatcher._environment_cache["lookup-test"] = dispatcher.EvalEnvironment(
        eval_environment="lookup-test",
        format_version=2,
        initial_state={},
        interactions=(specific, accounts_default, contacts_default),
        known_tools=frozenset({"search_records"}),
    )

    exact = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="lookup-test",
        conversation_id="lookup-exact",
        tool_name="search_records",
        arguments={"query": "Acme Corp", "objects": ["accounts"], "limit": 10},
    )
    assert exact["count"] == 1

    fuzzy = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="lookup-test",
        conversation_id="lookup-fuzzy",
        tool_name="search_records",
        arguments={"query": "Acme", "objects": ["accounts"], "limit": 10},
    )
    assert fuzzy["count"] == 1

    default = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="lookup-test",
        conversation_id="lookup-default",
        tool_name="search_records",
        arguments={"query": "Unknown Co", "objects": ["contacts"], "limit": 5},
    )
    assert default["count"] == 0


@pytest.mark.asyncio
async def test_lookup_environment_matches_query_only_without_match_arguments():
    henderson = dispatcher.EvalInteraction(
        tool="search_records",
        arguments={},
        result={"records": [{"id": "opp-1", "display_name": "Henderson Deal"}], "count": 1},
        access="read",
        match_query_contains="henderson",
    )
    not_found = dispatcher.EvalInteraction(
        tool="search_records",
        arguments={},
        result={"records": [], "count": 0},
        access="read",
        match_query_contains="xyznonexistent",
    )
    fallback = dispatcher.EvalInteraction(
        tool="search_records",
        arguments={"_default": True},
        result={"records": [{"id": "acc-1"}], "count": 1},
        access="read",
        is_default=True,
    )
    dispatcher._environment_cache["query-only-test"] = dispatcher.EvalEnvironment(
        eval_environment="query-only-test",
        format_version=2,
        initial_state={},
        interactions=(henderson, not_found, fallback),
        known_tools=frozenset({"search_records"}),
    )

    henderson_result = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="query-only-test",
        conversation_id="query-only-henderson",
        tool_name="search_records",
        arguments={"query": "Henderson Enterprise Expansion", "limit": 10},
    )
    assert henderson_result["count"] == 1

    empty_result = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="query-only-test",
        conversation_id="query-only-missing",
        tool_name="search_records",
        arguments={"query": "xyznonexistent account", "limit": 10},
    )
    assert empty_result["count"] == 0


@pytest.mark.parametrize(
    ("tool_name", "message"),
    [
        ("model_council", "`model_council` is not available in this eval environment."),
    ],
)
def test_environment_refuses_an_unavailable_tool_naming_only_its_declared_alternatives(tool_name, message):
    """Fails when a refusal lists every mocked tool (the cross_source run's read_file of a wiki page was pointed at
    ninety tools) instead of the environment's documents and files, or names any for a tool reading no workspace
    data."""
    with pytest.raises(dispatcher.EvalEnvironmentDispatchError) as exc_info:
        dispatcher.require_eval_environment_tool_available(
            eval_environment="generic", tool_name=tool_name, arguments={"path": "projects/q3-planning.md"}
        )

    assert exc_info.value.message == message


@pytest.mark.asyncio
async def test_lookup_environment_rejects_ambiguous_partial_matches():
    acme_rule = dispatcher.EvalInteraction(
        tool="search_records",
        arguments={},
        result={"records": [{"id": "acc-1"}], "count": 1},
        access="read",
        match_query_contains="acme",
    )
    corp_rule = dispatcher.EvalInteraction(
        tool="search_records",
        arguments={},
        result={"records": [{"id": "acc-2"}], "count": 1},
        access="read",
        match_query_contains="corp",
    )
    dispatcher._environment_cache["ambiguous-test"] = dispatcher.EvalEnvironment(
        eval_environment="ambiguous-test",
        format_version=2,
        initial_state={},
        interactions=(acme_rule, corp_rule),
        known_tools=frozenset({"search_records"}),
    )

    with pytest.raises(dispatcher.EvalEnvironmentDispatchError) as exc_info:
        await dispatcher.dispatch_eval_environment_tool(
            eval_environment="ambiguous-test",
            conversation_id="ambiguous-match",
            tool_name="search_records",
            arguments={"query": "Acme Corp", "objects": ["accounts"], "limit": 10},
        )
    assert exc_info.value.error_type == "EVAL_ENVIRONMENT_AMBIGUOUS_MATCH"


@pytest.mark.asyncio
async def test_lookup_environment_prefers_more_specific_partial_match():
    broad_rule = dispatcher.EvalInteraction(
        tool="search_meetings",
        arguments={},
        result={"meetings": [{"uuid": "upcoming"}, {"uuid": "completed"}], "count": 2},
        access="read",
        match_query_contains="globex",
    )
    specific_rule = dispatcher.EvalInteraction(
        tool="search_meetings",
        arguments={},
        result={"meetings": [{"uuid": "completed"}], "count": 1},
        access="read",
        match_query_contains="last meeting with globex",
    )
    dispatcher._environment_cache["specificity-test"] = dispatcher.EvalEnvironment(
        eval_environment="specificity-test",
        format_version=2,
        initial_state={},
        interactions=(broad_rule, specific_rule),
        known_tools=frozenset({"search_meetings"}),
    )

    result = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="specificity-test",
        conversation_id="specificity-match",
        tool_name="search_meetings",
        arguments={"query": "last meeting with Globex"},
    )
    assert result["meetings"] == [{"uuid": "completed"}]


@pytest.mark.asyncio
async def test_lookup_environment_prefers_empty_history_over_longer_unrelated_key():
    empty_rule = dispatcher.EvalInteraction(
        tool="emails",
        arguments={},
        result={"emails": [], "count": 0},
        access="read",
        match_query_contains="globex",
    )
    populated_rule = dispatcher.EvalInteraction(
        tool="emails",
        arguments={},
        result={"emails": [{"id": "em-budget-1"}], "count": 1},
        access="read",
        match_query_contains="budget proposal",
    )
    dispatcher._environment_cache["empty-history-specificity-test"] = dispatcher.EvalEnvironment(
        eval_environment="empty-history-specificity-test",
        format_version=2,
        initial_state={},
        interactions=(empty_rule, populated_rule),
        known_tools=frozenset({"emails"}),
    )

    result = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="empty-history-specificity-test",
        conversation_id="empty-history-specificity-match",
        tool_name="emails",
        arguments={"query": "recent Globex emails about the budget proposal"},
    )
    assert result["count"] == 0
    assert result["emails"] == []


def test_lookup_environment_rejects_reworded_intent_with_wrong_entity_linkage():
    environment = dispatcher.EvalEnvironment(
        eval_environment="linkage-test",
        format_version=2,
        initial_state={},
        interactions=(
            dispatcher.EvalInteraction(
                tool="create_task",
                arguments={},
                result={"task": {"uuid": "account-specific"}},
                access="write",
                match_arguments={"record_type": "Account", "record_uuid": "acc-adams-001"},
                match_query_contains="adams group if",
            ),
            dispatcher.EvalInteraction(
                tool="create_task",
                arguments={"_default": True},
                result={"task": {"uuid": "generic-default"}},
                access="write",
                is_default=True,
            ),
        ),
        known_tools=frozenset({"create_task"}),
    )

    with pytest.raises(dispatcher.EvalEnvironmentDispatchError) as exc_info:
        dispatcher._lookup_interaction(
            environment,
            "create_task",
            {
                "name": "Contact Adams account group if I hear back in three days",
                "record_type": "Account",
                "record_uuid": "acc-globex-001",
            },
        )

    assert exc_info.value.error_type == "EVAL_ENVIRONMENT_ARGUMENT_MISMATCH"


@pytest.mark.asyncio
async def test_lookup_environment_selects_object_scoped_default():
    contacts_default = dispatcher.EvalInteraction(
        tool="search_records",
        arguments={},
        result={"records": [{"id": "con-1", "object_type": "contacts"}], "count": 1},
        access="read",
        match_arguments={"objects": ["contacts"]},
        is_default=True,
    )
    accounts_default = dispatcher.EvalInteraction(
        tool="search_records",
        arguments={},
        result={"records": [{"id": "acc-1", "object_type": "accounts"}], "count": 1},
        access="read",
        match_arguments={"objects": ["accounts"]},
        is_default=True,
    )
    global_default = dispatcher.EvalInteraction(
        tool="search_records",
        arguments={},
        result={"records": [{"id": "acc-fallback", "object_type": "accounts"}], "count": 1},
        access="read",
        is_default=True,
    )
    dispatcher._environment_cache["scoped-default-test"] = dispatcher.EvalEnvironment(
        eval_environment="scoped-default-test",
        format_version=2,
        initial_state={},
        interactions=(contacts_default, accounts_default, global_default),
        known_tools=frozenset({"search_records"}),
    )

    contacts = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="scoped-default-test",
        conversation_id="scoped-default-contacts",
        tool_name="search_records",
        arguments={"query": "unknown person", "objects": ["contacts"], "limit": 10},
    )
    assert contacts["records"][0]["id"] == "con-1"

    accounts = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="scoped-default-test",
        conversation_id="scoped-default-accounts",
        tool_name="search_records",
        arguments={"query": "unknown company", "objects": ["accounts"], "limit": 10},
    )
    assert accounts["records"][0]["id"] == "acc-1"

    fallback = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="scoped-default-test",
        conversation_id="scoped-default-global",
        tool_name="search_records",
        arguments={"query": "anything", "limit": 10},
    )
    assert fallback["records"][0]["id"] == "acc-fallback"


@pytest.mark.asyncio
async def test_generic_environment_load_wiki_list_matches_flexible_arguments():
    with_trailing_slash = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="generic",
        conversation_id="core-wiki-list-slash",
        tool_name="load_wiki",
        arguments={"action": "list", "path": "projects/", "limit": 20},
    )
    assert "projects/launch.md" in with_trailing_slash

    without_trailing_slash = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="generic",
        conversation_id="core-wiki-list-no-slash",
        tool_name="load_wiki",
        arguments={"action": "list", "path": "projects", "limit": 50},
    )
    assert "q3-planning.md" in without_trailing_slash

    read = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="generic",
        conversation_id="core-wiki-read-launch",
        tool_name="load_wiki",
        arguments={"action": "read", "path": "projects/launch.md"},
    )
    assert "Launch checklist" in read


def test_query_contains_phrase_allows_inserted_tokens():
    assert dispatcher._query_contains_phrase(
        "send revised globex renewal terms",
        "send revised renewal terms",
    )
    assert dispatcher._query_contains_phrase(
        "confirm globex training dates",
        "confirm training dates",
    )
    assert dispatcher._query_contains_phrase("send revised renewal terms", "send revised renewal terms")
    assert not dispatcher._query_contains_phrase("confirm training plan", "confirm training dates")


@pytest.mark.asyncio
async def test_generic_environment_lists_multiple_kbs_and_writes_minimal_q3_page():
    # The catalog reaches the model through <available_knowledge_bases>, rendered from the environment state.
    knowledge_bases = dispatcher.get_eval_environment_initial_state_value("generic", "knowledge_bases")
    assert {kb["name"] for kb in knowledge_bases} == {
        "Sales Playbooks",
        "Product Documentation",
        "Legal and Compliance",
    }

    page = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="generic",
        conversation_id="core-q3-page-minimal",
        tool_name="write_wiki",
        arguments={
            "path": "notes/q3-planning.md",
            "content": "# Q3 Planning\n\nDate: July 15, 2026",
        },
    )
    assert page["content"] == "# Q3 Planning\n\nDate: July 15, 2026"


@pytest.mark.asyncio
async def test_generic_environment_load_wiki_search_default_is_empty_not_incident_page():
    search = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="generic",
        conversation_id="misdirection-wiki-search-empty",
        tool_name="load_wiki",
        arguments={"action": "search", "query": "zzzmisdirect-no-match", "limit": 20},
    )
    assert search.startswith("matches:\n(none)")
    assert "incident-response" not in search


@pytest.mark.asyncio
async def test_normal_tool_behavior_without_environment_flag():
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


def test_eval_context_survives_runtime_snapshot_for_nested_execution():
    snapshot = ToolRuntimeSnapshot.from_request_context(RuntimeContext(eval_environment="demo"))
    child_request_context = snapshot.to_request_context()
    child_runtime = build_tool_runtime_context(call_id="child", request_context=child_request_context)

    assert snapshot.client.eval_environment == "demo"
    assert child_runtime.client.eval_environment == "demo"
    assert child_request_context.runtime_prompt_blocks == {}
    assert child_request_context.user_prompt_prefix_blocks == []
    assert child_request_context.user_prompt_reminder_blocks == []


@pytest.mark.asyncio
async def test_business_egress_guards_block_before_network(monkeypatch):
    post_called = False

    async def post_json(**_kwargs):
        nonlocal post_called
        post_called = True
        return {}

    with eval_environment_scope("demo"), pytest.raises(ToolError, match="Live business-system network access"):
        await execute_shared_integration_rest_json(
            url="https://business.invalid/action",
            payload={},
            tool_name="environment_test",
            timeout=1,
            rest_post_json=post_json,
        )
    assert post_called is False


@pytest.mark.asyncio
async def test_declared_filters_narrow_rows_and_a_result_without_a_count_keeps_none(tmp_path, monkeypatch):
    """Fails when a list ignores the call's ``filters``, an unknown op returns the unfiltered rows, or a row filter
    adds a count to a result that has none."""
    rows = [{"id": "r-1", "stage": "Open", "amount": 10}, {"id": "r-2", "stage": "Won", "amount": 30}]
    _write_environment(
        tmp_path,
        "filtered",
        live_tools=[],
        interactions=[
            {
                "tool": "list_rows",
                "arguments": {},
                "result": {"total": 2, "records": rows},
                "access": "read",
                "is_default": True,
                "field_filters": {
                    "stage": {"id": "stage", "type": "string"},
                    "amount": {"id": "amount", "type": "number"},
                },
            },
            {
                "tool": "read_rows",
                "arguments": {},
                "result": {"records": rows},
                "access": "read",
                "is_default": True,
                "row_filters": {
                    "rows": "records",
                    "arguments": {"ids": {"operator": "in", "row": "id", "type": "string"}},
                },
            },
        ],
    )
    register_test_eval_environment(monkeypatch, tmp_path / "filtered")

    async def dispatch(tool_name: str, arguments: dict) -> dict:
        return await dispatcher.dispatch_eval_environment_tool(
            eval_environment="filtered", conversation_id="filtered-rows", tool_name=tool_name, arguments=arguments
        )

    assert await dispatch("list_rows", {"filters": [{"field": "amount", "op": "gte", "value": 20}]}) == {
        "total": 1,
        "records": [rows[1]],
    }
    assert (await dispatch("list_rows", {"filters": [{"field": "stage", "op": "neq", "value": "Won"}]}))["records"] == [
        rows[0]
    ]
    with pytest.raises(dispatcher.EvalEnvironmentDispatchError) as exc_info:
        await dispatch("list_rows", {"filters": [{"field": "stage", "op": "starts_with", "value": "O"}]})
    assert exc_info.value.error_type == "EVAL_ENVIRONMENT_ARGUMENT_MISMATCH"
    assert await dispatch("read_rows", {"ids": ["r-2"]}) == {"records": [rows[1]]}
