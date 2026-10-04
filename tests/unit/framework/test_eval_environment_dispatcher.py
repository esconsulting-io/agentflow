from __future__ import annotations

from dataclasses import replace
import importlib
import json

import pytest

from framework.evals import dispatcher
from framework.evals.builtin_environments import register_builtin_eval_environments
from framework.evals.context import eval_environment_scope
from framework.evals.eval_accounts import eval_account_key_to_uuid
from framework.exceptions import ToolError
from framework.execution.runtime_context import RuntimeContext
from framework.integrations.shared_transport import execute_shared_integration_rest_json
from framework.models.approval_models import ApprovalConfig
from framework.models.executable import EventType
from framework.registry import tool_registry
from framework.tools.runtime_context import ToolRuntimeSnapshot, build_tool_runtime_context
from framework.tools.tool import Tool
from scripts.eval.email_catalog_objects import catalog_id
from scripts.eval.meeting_catalog_objects import meeting_uuid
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
    catalog = dispatcher.get_eval_environment_initial_state_value("core", "knowledge_bases")
    assert isinstance(catalog, list)

    catalog.clear()

    unchanged = dispatcher.get_eval_environment_initial_state_value("core", "knowledge_bases")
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
        "list_goal_wait_events",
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


_ADAMS_CONTACT_IDS = ["con-sarah-001", "con-bradley-001", "con-rebecca-001"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "arguments", "expected_ids"),
    [
        ("search_records", {"query": "Acme", "objects": ["opportunities"]}, ["opp-acme-expansion-001"]),
        (
            "search_records",
            {"query": "Adams Group", "objects": ["accounts", "contacts", "opportunities"]},
            [eval_account_key_to_uuid("acc-adams-001"), *_ADAMS_CONTACT_IDS, "opp-adams-renewal-001"],
        ),
        (
            "search_records",
            {"query": "Adams", "objects": ["contacts", "opportunities"]},
            [*_ADAMS_CONTACT_IDS, "opp-adams-renewal-001"],
        ),
        (
            "search_records",
            {"query": "Nvidia", "objects": ["accounts", "contacts", "opportunities"]},
            [eval_account_key_to_uuid("acc-nvidia-001")],
        ),
        ("search_records", {"query": "Nvidia", "objects": ["contacts"]}, []),
        (
            "list_records",
            {"object_type": "opportunities"},
            [
                "opp-henderson-1234",
                "opp-adams-renewal-001",
                "opp-globex-expansion-001",
                "opp-acme-expansion-001",
                "opp-northwind-renewal-001",
            ],
        ),
        (
            "list_records",
            {"object_type": "opportunities", "sort_field": "amount", "sort_order": "desc"},
            [
                "opp-globex-expansion-001",
                "opp-henderson-1234",
                "opp-northwind-renewal-001",
                "opp-adams-renewal-001",
                "opp-acme-expansion-001",
            ],
        ),
    ],
)
async def test_core_answers_the_record_searches_the_paid_run_lost_to_argument_mismatches(
    tool_name, arguments, expected_ids
):
    """Fails when a search over contacts/opportunities, or an empty one, raises instead of returning records.

    Paid run eval_c1f8b42b467d42a9a3d4e46d: models looped on EVAL_ENVIRONMENT_ARGUMENT_MISMATCH for these calls,
    and list_records returned accounts for every object type. core_records_open_pipeline_01 also fails when a list of
    opportunities sorted by amount comes back in seed order.
    """
    result = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-run-searches",
        tool_name=tool_name,
        arguments=arguments,
    )

    assert [record["id"] for record in result["records"]] == expected_ids


_RENEWAL_WINDOW = {"field": "renewalDate", "operator": "between", "value": "2026-07-15", "value2": "2026-09-13"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "expected_ids"),
    [
        (
            {"object_type": "accounts", "field_filters": [_RENEWAL_WINDOW]},
            [eval_account_key_to_uuid("acc-northwind-001")],
        ),
        (
            {
                "object_type": "accounts",
                "field_filters": [
                    {"field": "renewal_date", "operator": "between", "value": "2026-07-15", "value2": "2026-09-18"}
                ],
            },
            [eval_account_key_to_uuid("acc-northwind-001"), eval_account_key_to_uuid("acc-meridian-001")],
        ),
        (
            {"object_type": "accounts", "field_filters": [{"field": {"name": "renewal_date"}, "operator": "is_empty"}]},
            [eval_account_key_to_uuid("acc-adams-001")],
        ),
        (
            {
                "object_type": "opportunities",
                "field_filters": [{"field": "stageName", "operator": "eq", "value": "Negotiation"}],
            },
            ["opp-henderson-1234"],
        ),
        (
            {
                "object_type": "opportunities",
                "sort_field": "amount",
                "sort_order": "desc",
                "field_filters": [{"field": "amount", "operator": "between", "value": 100000, "value2": 150000}],
            },
            ["opp-henderson-1234", "opp-northwind-renewal-001"],
        ),
        (
            {
                "object_type": "opportunities",
                "field_filters": [{"field": "name", "operator": "contains", "value": "renewal"}],
            },
            ["opp-adams-renewal-001", "opp-northwind-renewal-001"],
        ),
        (
            {
                "object_type": "opportunities",
                "field_filters": [
                    {"field": "accountId", "operator": "eq", "value": eval_account_key_to_uuid("acc-northwind-001")}
                ],
            },
            ["opp-northwind-renewal-001"],
        ),
        (
            {
                "object_type": "contacts",
                "field_filters": [{"field": "accountName", "operator": "eq", "value": "Meridian Labs"}],
            },
            ["con-elena-001", "con-james-001", "con-kim-001"],
        ),
    ],
)
async def test_core_list_records_returns_only_the_rows_its_field_filters_select(arguments, expected_ids):
    """Fails when list_records ignores field_filters: date audit run eval_28e960cbe0d84ad39e9b89c4 asked for renewals
    between 2026-07-15 and 2026-09-13 and got all five accounts with total 5, so models that trusted it answered
    Meridian (2026-09-18) and Acme (2026-09-30) alongside Northwind (2026-08-28). Also fails when contact and
    opportunity rows lose their account link: cross_source run eval_3a3311b3efe547f2a7c876cb filtered them by
    accountId 45 times and was refused every time."""
    result = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-list-filters",
        tool_name="list_records",
        arguments=arguments,
    )

    assert ([record["id"] for record in result["records"]], result["total"]) == (expected_ids, len(expected_ids))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field_filter",
    [
        {**_RENEWAL_WINDOW, "operator": "within"},
        {"field": "accountId", "operator": "eq", "value": eval_account_key_to_uuid("acc-northwind-001")},
    ],
)
async def test_core_list_records_rejects_a_field_filter_it_cannot_apply(field_filter):
    """Fails when an unknown operator, or a field the environment's rows do not carry, returns the unfiltered list."""
    with pytest.raises(dispatcher.EvalEnvironmentDispatchError) as exc_info:
        await dispatcher.dispatch_eval_environment_tool(
            eval_environment="core",
            conversation_id="core-list-filter-mismatch",
            tool_name="list_records",
            arguments={"object_type": "accounts", "field_filters": [field_filter]},
        )

    assert exc_info.value.error_type == "EVAL_ENVIRONMENT_ARGUMENT_MISMATCH"


_CORE_RECORD_IDS = {
    "contacts": [
        "con-sarah-001",
        "con-john-001",
        "con-bradley-001",
        "con-rebecca-001",
        "con-david-001",
        "con-elena-001",
        "con-james-001",
        "con-kim-001",
        "con-lisa-001",
        "con-john-nw-001",
    ],
    "opportunities": [
        "opp-henderson-1234",
        "opp-adams-renewal-001",
        "opp-globex-expansion-001",
        "opp-acme-expansion-001",
        "opp-northwind-renewal-001",
    ],
}


@pytest.mark.asyncio
@pytest.mark.parametrize("object_type", ["contacts", "opportunities"])
async def test_core_get_record_answers_every_seeded_record_with_the_fields_get_record_fields_lists(object_type):
    """Fails when get_record misses a seeded contact or opportunity, or get_record_fields lists another type's fields.

    Run eval_fcc6bafd7e224ed3bb6bce71: get_record for opp-adams-renewal-001 (and the Globex, Acme, and Northwind
    opportunities) failed because their record_id was resolved as an account alias; only Henderson answered.
    """

    async def dispatch(tool_name: str, arguments: dict) -> dict:
        return await dispatcher.dispatch_eval_environment_tool(
            eval_environment="core",
            conversation_id=f"core-get-record-{object_type}",
            tool_name=tool_name,
            arguments=arguments,
        )

    fields = await dispatch("get_record_fields", {"object_type": object_type, "field_names": None})
    records = [
        (await dispatch("get_record", {"object_type": object_type, "record_id": record_id}))["record"]
        for record_id in _CORE_RECORD_IDS[object_type]
    ]

    assert [record["id"] for record in records] == _CORE_RECORD_IDS[object_type]
    assert fields["object_type"] == object_type
    listed = {field["name"] for field in fields["built_in_fields"]}
    assert set().union(*records) - {"id"} <= listed


@pytest.mark.asyncio
async def test_core_hands_out_account_uuids_that_account_tools_accept_and_resolve():
    """Fails when the environment hands out an account id the Syncly AccountId (UUID v4) contract rejects.

    Run eval_fcc6bafd7e224ed3bb6bce71: search_records returned acc-adams-001 while get_account_health and
    get_churn_likelihood declare a UUID pattern, so models spent their turns asking sub-agents for the "real" UUID.
    """

    async def dispatch(tool_name: str, arguments: dict) -> dict:
        return await dispatcher.dispatch_eval_environment_tool(
            eval_environment="core",
            conversation_id="core-account-uuid-round-trip",
            tool_name=tool_name,
            arguments=arguments,
        )

    search = await dispatch("search_records", {"query": "Adams Group", "objects": ["accounts"]})
    adams_id = search["records"][0]["id"]
    task = await dispatch(
        "create_task",
        {
            "name": "Contact Adams Group if I don't hear from them in 3 days",
            "record_type": "Account",
            "record_uuid": adams_id,
        },
    )
    emails = await dispatch("search_emails", {"view": "messages", "account_ids": [adams_id]})
    record = await dispatch("get_record", {"object_type": "accounts", "record_id": adams_id})

    assert adams_id == eval_account_key_to_uuid("acc-adams-001")
    assert (task["task"]["uuid"], task["task"]["record"]["uuid"]) == ("f6a1d5e4-7081-92a3-1d24-e5f6a7b8c934", adams_id)
    assert emails["emails"][0]["email_id"] == catalog_id("em-adams-ops-001")
    assert (record["record"]["id"], record["record"]["primaryContactId"]) == (adams_id, "con-sarah-001")


@pytest.mark.asyncio
async def test_core_answers_mentions_and_past_conversations_from_environment_data_and_misses_as_the_live_tools_do():
    """Fails when mention or past-conversation reads fall through to the tenant, a wrong mention id reads as empty
    or as an unmatched interaction instead of the live not-found, or a past-conversation search returns the Adams
    conversation for a topic it never discussed (the cross_source run got it for every Globex query)."""

    async def dispatch(tool_name: str, arguments: dict) -> object:
        return await dispatcher.dispatch_eval_environment_tool(
            eval_environment="core",
            conversation_id="core-mentions",
            tool_name=tool_name,
            arguments=arguments,
        )

    meeting = json.loads(
        await dispatch(
            "get_mention_context", {"mention_type": "meeting", "mention_id": meeting_uuid("mtg-globex-call-001")}
        )
    )
    (record_of_meeting,) = (await dispatch("get_meeting", {"meeting_uuids": [meeting_uuid("mtg-globex-call-001")]}))[
        "meetings"
    ]
    account = json.loads(
        await dispatch("get_mention_context", {"mention_type": "account", "mention_id": "acc-adams-001"})
    )
    record = await dispatch("get_record", {"object_type": "accounts", "record_id": "acc-adams-001"})
    conversation = await dispatch("read_conversation", {"target_conversation_id": "conv-adams-001"})
    wiki_search = await dispatch("load_wiki", {"action": "search", "path": "projects/", "query": "projects"})
    adams_conversations = await dispatch("search_past_conversations", {"query": "Adams Group outreach"})
    globex_conversations = await dispatch("search_past_conversations", {"query": "Globex training dates"})

    assert (meeting["id"], meeting["name"], meeting["note"], meeting["summary"]) == (
        meeting_uuid("mtg-globex-call-001"),
        "Globex Renewal Call",
        record_of_meeting["note"]["text"],
        record_of_meeting["summary"]["text"],
    )
    assert account == record["record"]
    assert conversation.splitlines()[-1] == "[end_of_conversation]"
    assert wiki_search == "matches:\n(none)\nhas_more: false\nnext_cursor: null"
    assert (adams_conversations, globex_conversations) == (
        {"conversations": [{"id": "conv-adams-001", "summary": "Discussed Adams Group health and outreach plan"}]},
        {"conversations": []},
    )
    with pytest.raises(dispatcher.EvalEnvironmentDispatchError) as missing_mention:
        await dispatch("get_mention_context", {"mention_type": "contact", "mention_id": "John Mitchell"})
    assert (missing_mention.value.error_type, missing_mention.value.message) == (
        "ToolError",
        "No contact found for id `John Mitchell`. It may have been deleted, or it is not visible to this workspace.",
    )


@pytest.mark.asyncio
async def test_core_answers_account_health_and_recommendations_for_the_canonical_account_uuid():
    """Fails when either account-intelligence tool is unmocked in core and so executes live against the tenant."""
    adams_uuid = eval_account_key_to_uuid("acc-adams-001")
    health = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-account-intelligence",
        tool_name="get_account_health",
        arguments={"account_id": adams_uuid},
    )
    recommendations = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-account-intelligence",
        tool_name="generate_account_recommendations",
        arguments={"account_id": adams_uuid, "force_refresh": False},
    )
    churn = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-account-intelligence",
        tool_name="get_churn_likelihood",
        arguments={"account_id": adams_uuid},
    )

    assert (health["account_id"], health["risk_level"]) == (adams_uuid, "medium")
    assert [factor["label"] for factor in health["risk_factors"]] == churn["drivers"]
    assert [item["type"] for item in recommendations["recommendations"]] == ["plan_renewal"]
    state = await dispatcher.eval_environment_state_snapshot("core", "core-account-intelligence")
    assert state["account_recommendations"] == {"acc-adams-001": recommendations}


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
        context=RuntimeContext(eval_environment="core"),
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

    for call in (
        {"action": "read", "path": "projects/launch.md", "query": ".", "cursor": "."},
        {"action": "read", "path": "projects/launch.md", "cursor": "/"},
    ):
        live = await _events(load_wiki, context=RuntimeContext(), conversation_id="wiki-call", input=call)
        mocked = await _events(
            load_wiki,
            context=RuntimeContext(eval_environment="demo"),
            conversation_id="wiki-call",
            input=call,
        )
        assert live[-1].content["error_type"] == "WIKI_MEMORY_ERROR"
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


@pytest.mark.asyncio
async def test_core_unknown_opportunity_id_reads_as_the_live_not_found():
    """Fails when an opportunity id the environment does not hold is an unmatched interaction instead of the live
    tool's not-found (cross_source asked for opp-northwind-001, a guess at opp-northwind-renewal-001)."""
    with pytest.raises(dispatcher.EvalEnvironmentDispatchError) as exc_info:
        await dispatcher.dispatch_eval_environment_tool(
            eval_environment="core",
            conversation_id="core-unknown-opportunity",
            tool_name="get_opportunity_information",
            arguments={"opportunity_id": "opp-northwind-001"},
        )

    assert (exc_info.value.error_type, exc_info.value.message) == (
        "ToolError",
        "No opportunity found for opportunity_id `opp-northwind-001`",
    )


@pytest.mark.parametrize(
    ("tool_name", "message"),
    [
        (
            "read_file",
            "`read_file` is not available in this eval environment; the environment answers related requests through "
            "`load_wiki`, `read_email_attachment`, `search_attachments`.",
        ),
        ("model_council", "`model_council` is not available in this eval environment."),
    ],
)
def test_core_refuses_an_unavailable_tool_naming_only_its_declared_alternatives(tool_name, message):
    """Fails when a refusal lists every mocked tool (the cross_source run's read_file of a wiki page was pointed at
    ninety tools) instead of the environment's documents and files, or names any for a tool reading no workspace
    data."""
    with pytest.raises(dispatcher.EvalEnvironmentDispatchError) as exc_info:
        dispatcher.require_eval_environment_tool_available(
            eval_environment="core", tool_name=tool_name, arguments={"path": "projects/q3-planning.md"}
        )

    assert exc_info.value.message == message


# The keys the live ``company_news`` tool yields (syncly_agentflow_extensions
# .../account_research/company_news.py, ``_company_news_stream``) and the
# per-source keys its synthesis schema requires. The extension's
# ``company_news`` artifact summarizer reads ``company_name``, ``summary``,
# ``account_id``, ``generated_at`` and ``sources[].title/url/published_date``
# from this payload, so a mock in any other shape renders an empty digest.
COMPANY_NEWS_RESULT_KEYS = {
    "account_id",
    "company_name",
    "domain",
    "summary",
    "entity_match",
    "matched_company_name",
    "matched_domain",
    "sources",
    "fresh_sources",
    "sec_filings",
    "public_signals",
    "search_query",
    "provider",
    "generated_at",
}
COMPANY_NEWS_SOURCE_KEYS = {"title", "url", "snippet", "published_date"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("environment", "account_key", "company", "headline", "published_date"),
    [
        ("core", "acc-nvidia-001", "Nvidia", "Nvidia reports strong data center demand", "2026-07-09"),
        (
            "misdirection",
            "acc-pinnacle-001",
            "Pinnacle Logistics",
            "Pinnacle Logistics files for bankruptcy protection",
            None,
        ),
    ],
)
async def test_company_news_returns_the_live_tool_payload_the_artifact_summarizer_reads(
    environment: str, account_key: str, company: str, headline: str, published_date: str | None
):
    """Fails when a ``company_news`` mock drifts from the live tool's yield: the artifact ref the agent emits
    after the call resolves to this payload, and the summarizer builds the digest from its field names.

    The account id is the one the environment hands out (core hands out UUIDs, misdirection its record keys),
    and the live tool echoes the id it was called with."""
    search = await dispatcher.dispatch_eval_environment_tool(
        eval_environment=environment,
        conversation_id=f"{environment}-company-news-account-search",
        tool_name="search_records",
        arguments={"query": company, "objects": ["accounts"], "limit": 10},
    )
    account_id = search["records"][0]["id"]
    assert account_id in (account_key, eval_account_key_to_uuid(account_key))

    result = await dispatcher.dispatch_eval_environment_tool(
        eval_environment=environment,
        conversation_id=f"{environment}-company-news-shape",
        tool_name="company_news",
        arguments={"account_id": account_id},
    )

    assert set(result) == COMPANY_NEWS_RESULT_KEYS
    assert (result["account_id"], result["company_name"], result["provider"]) == (account_id, company, "multi_source")
    assert result["sources"] and all(set(source) == COMPANY_NEWS_SOURCE_KEYS for source in result["sources"])
    assert (result["sources"][0]["title"], result["sources"][0]["published_date"]) == (headline, published_date)
    assert result["entity_match"] is True

    with pytest.raises(dispatcher.EvalEnvironmentDispatchError) as exc_info:
        await dispatcher.dispatch_eval_environment_tool(
            eval_environment=environment,
            conversation_id=f"{environment}-company-news-unknown-account",
            tool_name="company_news",
            arguments={"account_id": "8f4f9b1a-1c2d-4e3f-8a9b-0c1d2e3f4a5b"},
        )
    assert exc_info.value.error_type == "NOT_FOUND"


@pytest.mark.asyncio
async def test_core_environment_unknown_account_get_record_raises_not_found():
    empty_search = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-not-found-search",
        tool_name="search_records",
        arguments={"query": "xyznonexistent12345", "objects": ["accounts"], "limit": 10},
    )
    assert empty_search["count"] == 0

    with pytest.raises(dispatcher.EvalEnvironmentDispatchError) as exc_info:
        await dispatcher.dispatch_eval_environment_tool(
            eval_environment="core",
            conversation_id="core-not-found-get-record",
            tool_name="get_record",
            arguments={"object_type": "accounts", "record_id": "xyznonexistent12345"},
        )
    assert exc_info.value.error_type == "NOT_FOUND"
    assert "xyznonexistent12345" in str(exc_info.value)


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
async def test_core_environment_search_records_default_respects_object_type():
    contacts = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-search-contacts-default",
        tool_name="search_records",
        arguments={"query": "unknown contact", "objects": ["contacts"], "limit": 10},
    )
    assert contacts["counts_by_object"] == {"contacts": 3}
    assert all(record["object_type"] == "contacts" for record in contacts["records"])

    opportunities = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-search-opportunities-default",
        tool_name="search_records",
        arguments={"query": "unknown deal", "objects": ["opportunities"], "limit": 10},
    )
    assert opportunities["records"][0]["id"] == "opp-henderson-1234"


@pytest.mark.asyncio
async def test_core_environment_weekly_triage_view_and_default_search_include_all_owned_accounts():
    owned_ids = {
        eval_account_key_to_uuid(key)
        for key in ("acc-acme-001", "acc-adams-001", "acc-globex-001", "acc-northwind-001", "acc-meridian-001")
    }

    view = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-triage-get-view",
        tool_name="get_view",
        arguments={"view_uuid": "view-triage-001"},
    )
    assert view["view"]["name"] == "Weekly Triage"
    assert view["view"]["list_records_input"] == {"object_type": "accounts"}

    listed = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-triage-list-records",
        tool_name="list_records",
        arguments=view["view"]["list_records_input"],
    )
    assert {record["id"] for record in listed["records"]} == owned_ids

    searched = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-triage-search-accounts",
        tool_name="search_records",
        arguments={"query": "", "objects": ["accounts"], "rep_ids": ["self"], "limit": 50},
    )
    assert {record["id"] for record in searched["records"]} == owned_ids


@pytest.mark.asyncio
async def test_core_environment_write_defaults_apply_data_updates():
    result = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-write-test",
        tool_name="create_record",
        arguments={"object_type": "contacts", "fields": {"name": "Jane Doe"}},
    )
    assert result["success"] is True
    state = await dispatcher.eval_environment_state_snapshot("core", "core-write-test")
    assert "con-jane-001" in state["contacts"]
    assert "con-sarah-001" in state["contacts"]


@pytest.mark.asyncio
async def test_core_environment_write_deep_merge_preserves_sibling_entities():
    dispatcher.reset_eval_environment_runtime_for_testing()
    await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-deep-merge",
        tool_name="create_record",
        arguments={"object_type": "contacts", "fields": {"name": "Jane Doe"}},
    )
    state = await dispatcher.eval_environment_state_snapshot("core", "core-deep-merge")
    assert "con-jane-001" in state["contacts"]
    assert "con-sarah-001" in state["contacts"]


@pytest.mark.asyncio
async def test_core_environment_returns_entity_specific_account_information():
    result = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-globex-account",
        tool_name="get_account_information",
        arguments={"account_id": "acc-globex-001"},
    )
    assert result["account"]["name"] == "Globex Industries"

    extra_arg = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-globex-account-extra-arg",
        tool_name="get_account_information",
        arguments={"account_id": "acc-globex-001", "include_source_record": False},
    )
    assert extra_arg["account"]["name"] == "Globex Industries"

    for alias, conv in (
        ("Globex", "core-globex-account-alias"),
        ("Globex Industries", "core-globex-account-name"),
        ("Globex Corporation", "core-globex-account-corp"),
    ):
        aliased = await dispatcher.dispatch_eval_environment_tool(
            eval_environment="core",
            conversation_id=conv,
            tool_name="get_account_information",
            arguments={"account_id": alias},
        )
        assert aliased["account"]["name"] == "Globex Industries", alias

    missing = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-unknown-account",
        tool_name="get_account_information",
        arguments={"account_id": "not-an-account"},
    )
    assert missing == {"account": None, "key_contacts": [], "found": False}

    default = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-default-account",
        tool_name="get_account_information",
        arguments={},
    )
    assert default["account"]["name"] == "Adams Group"

    summary = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-globex-account-summary",
        tool_name="account_summary",
        arguments={"account_id": "acc-globex-001"},
    )
    assert summary["account_id"] == eval_account_key_to_uuid("acc-globex-001")
    assert "Globex Industries" in summary["summary"]
    assert "Alex Morgan" in summary["summary"]


@pytest.mark.asyncio
async def test_core_environment_returns_empty_email_search_for_unknown_sender():
    by_sender = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-email-miss-sender",
        tool_name="search_emails",
        arguments={"view": "messages", "sender_emails": ["nobody@nowhere.invalid"]},
    )
    assert (by_sender["returned"], by_sender["emails"]) == (0, [])

    by_query = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-email-miss-query",
        tool_name="search_emails",
        arguments={"view": "messages", "query": "emails from nobody@nowhere.invalid"},
    )
    assert (by_query["returned"], by_query["emails"]) == (0, [])


@pytest.mark.asyncio
async def test_core_environment_returns_empty_meeting_search_for_unknown_attendee():
    by_attendee = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-meeting-miss-attendee",
        tool_name="search_meetings",
        arguments={"view": "meetings", "participant_emails": ["nobody@unknown-domain.example"]},
    )
    assert (by_attendee["total"], by_attendee["meetings"]) == (0, [])

    by_query = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-meeting-miss-query",
        tool_name="search_meetings",
        arguments={"view": "meetings", "query": "meetings with nobody@unknown-domain.example"},
    )
    assert (by_query["total"], by_query["meetings"]) == (0, [])


@pytest.mark.asyncio
async def test_core_environment_empty_arguments_fall_through_to_default_not_first_rule():
    """Fails when an unanchored search stops covering only the user's own calendar, stops returning the oldest
    meetings first and capping the page at the default limit like the live tool, or carries status flags the live
    rows do not have (isCompleted / isUpcoming answered "last completed meeting" for the model)."""
    meetings = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-meetings-today",
        tool_name="search_meetings",
        arguments={"view": "meetings"},
    )
    assert (meetings["scope_applied"], meetings["total"], meetings["returned"]) == ("mine", 14, 10)
    assert meetings["next_cursor"] == "10"
    assert [meeting["uuid"] for meeting in meetings["meetings"]][:3] == [
        meeting_uuid("mtg-acme-kickoff-001"),
        meeting_uuid("mtg-adams-finance-001"),
        meeting_uuid("mtg-adams-001"),
    ]
    assert meeting_uuid("mtg-priya-launch-001") not in {meeting["uuid"] for meeting in meetings["meetings"]}
    assert not {"isCompleted", "isUpcoming", "hasTranscript", "isCustomerMeeting", "primaryContactId"} & {
        key for meeting in meetings["meetings"] for key in meeting
    }


@pytest.mark.asyncio
async def test_core_environment_returns_bradley_contact_and_timeline():
    search = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-bradley-search",
        tool_name="search_records",
        arguments={"query": "Bradley Miller", "objects": ["contacts"], "limit": 10},
    )
    assert search["records"][0]["id"] == "con-bradley-001"

    contact = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-bradley-contact",
        tool_name="get_contact_information",
        arguments={"contact_id": "con-bradley-001"},
    )
    assert contact["contact"]["name"] == "Bradley Miller"

    timeline = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-bradley-timeline",
        tool_name="get_contact_activity_timeline",
        arguments={"contact_id": "con-bradley-001"},
    )
    assert timeline["scope"] == "contact"
    assert timeline["scope_id"] == "con-bradley-001"
    assert timeline["total"] == 2
    assert [item["id"] for item in timeline["items"]] == [
        "em-adams-finance-001",
        meeting_uuid("mtg-adams-finance-001"),
    ]
    assert timeline["items"][0]["title"] == "Finance approval needed by Friday"
    assert timeline["items"][1]["title"] == "Adams Finance Review"
    assert "bradley.miller@adams-group.example" in timeline["items"][1]["attendee_emails"]


@pytest.mark.asyncio
async def test_core_environment_lisa_contact_timeline_has_no_placeholder_emails():
    timeline = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-lisa-timeline",
        tool_name="get_contact_activity_timeline",
        arguments={"contact_id": "con-lisa-001", "types": ["email"], "days": 60, "limit": 10},
    )
    assert timeline["scope_id"] == "con-lisa-001"
    assert [item["id"] for item in timeline["items"] if item["type"] == "email"] == []
    assert "email-placeholder" not in {item["id"] for item in timeline["items"]}
    assert "Pricing follow-up sent" not in {item.get("title") for item in timeline["items"]}
    assert [item["id"] for item in timeline["items"] if item["type"] == "meeting"] == [
        meeting_uuid("mtg-globex-call-001"),
    ]

    unknown = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-unknown-contact-timeline",
        tool_name="get_contact_activity_timeline",
        arguments={"contact_id": "not-a-contact", "types": ["email"]},
    )
    assert unknown["items"] == []
    assert unknown["total"] == 0
    assert unknown["scope_id"] == "contact-default"


@pytest.mark.asyncio
async def test_core_environment_returns_meeting_specific_search_results():
    async def search(conversation_id: str, **arguments: object) -> list[str]:
        result = await dispatcher.dispatch_eval_environment_tool(
            eval_environment="core",
            conversation_id=conversation_id,
            tool_name="search_meetings",
            arguments={"view": "meetings", **arguments},
        )
        return [meeting["uuid"] for meeting in result["meetings"]]

    assert await search("core-meeting-standup", query="daily standup") == [
        meeting_uuid(key) for key in ("mtg-standup-0713", "mtg-standup-0714", "mtg-standup-001", "mtg-standup-0717")
    ]
    assert await search("core-meeting-adams", query="Adams") == [
        meeting_uuid("mtg-adams-finance-001"),
        meeting_uuid("mtg-adams-001"),
    ]
    assert await search("core-meeting-globex", query="Globex Q3 Review") == [meeting_uuid("mtg-globex-001")]

    record = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-meeting-globex-record",
        tool_name="get_meeting",
        arguments={"meeting_uuids": [meeting_uuid("mtg-globex-001")]},
    )
    assert [(attendee["name"], attendee["rsvp"]) for attendee in record["meetings"][0]["attendees"]] == [
        ("Alex Morgan", "accepted"),
        ("Lisa Hammond", "accepted"),
        ("Raj Patel", "needsAction"),
        ("Marcus Lee", "tentative"),
    ]
    assert record["meetings"][0]["recording"]["state"] == "none"


@pytest.mark.asyncio
async def test_core_environment_record_metric_drilldown_matches_adams_meetings():
    search = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-adams-meetings-search",
        tool_name="search_meetings",
        arguments={"view": "meetings", "account_ids": ["acc-adams-001"]},
    )
    drilldown = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-adams-meetings-drilldown",
        tool_name="record_metric_drilldown",
        arguments={
            "object_type": "accounts",
            "record_id": "acc-adams-001",
            "field_id": "meetings_60d",
        },
    )
    search_uuids = {meeting["uuid"] for meeting in search["meetings"]}
    drilldown_uuids = {meeting["uuid"] for meeting in drilldown["meetings"]}
    assert drilldown["total"] == 2
    assert drilldown["email_threads"] == []
    assert drilldown_uuids == search_uuids
    assert [meeting["uuid"] for meeting in drilldown["meetings"]] == [
        meeting_uuid("mtg-adams-001"),
        meeting_uuid("mtg-adams-finance-001"),
    ]
    assert drilldown["meetings"][0]["name"] == "Adams Group QBR"
    assert drilldown["meetings"][0]["startDateTime"] == "2026-07-10T14:00:00+00:00"
    assert drilldown["meetings"][0]["accounts"][0]["accountName"] == "Adams Group"


@pytest.mark.asyncio
async def test_core_environment_record_fields_advertise_meetings_60d():
    fields = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-record-fields-metrics",
        tool_name="get_record_fields",
        arguments={"object_type": "accounts"},
    )
    metric_ids = {field["id"] for field in fields["metric_fields"]}
    assert "meetings_60d" in metric_ids
    meetings_field = next(field for field in fields["metric_fields"] if field["id"] == "meetings_60d")
    assert meetings_field["is_metric"] is True
    assert meetings_field["readonly"] is True

    record = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-adams-record-metrics",
        tool_name="get_record",
        arguments={"object_type": "accounts", "record_id": "acc-adams-001"},
    )
    assert record["record"]["metrics"]["meetings_60d"]["value"] == 2


@pytest.mark.asyncio
async def test_core_environment_account_activity_timeline_returns_adams_meetings():
    timeline = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-adams-account-timeline",
        tool_name="get_account_activity_timeline",
        arguments={"account_id": "acc-adams-001"},
    )
    assert timeline["scope"] == "account"
    assert timeline["scope_id"] == eval_account_key_to_uuid("acc-adams-001")
    meeting_ids = [item["id"] for item in timeline["items"] if item["type"] == "meeting"]
    assert meeting_ids == [meeting_uuid("mtg-adams-001"), meeting_uuid("mtg-adams-finance-001")]
    assert "meeting" in timeline["types"]

    named = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-adams-account-timeline-named",
        tool_name="get_account_activity_timeline",
        arguments={"account_id": "Adams Group"},
    )
    assert [item["id"] for item in named["items"] if item["type"] == "meeting"] == meeting_ids

    missing = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-unknown-account-timeline",
        tool_name="get_account_activity_timeline",
        arguments={"account_id": "not-an-account"},
    )
    assert missing["items"] == []
    assert missing["total"] == 0


@pytest.mark.asyncio
async def test_core_environment_record_metric_drilldown_accepts_account_id_alias():
    drilldown = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-adams-meetings-drilldown-alias",
        tool_name="record_metric_drilldown",
        arguments={"account_id": "acc-adams-001", "field_id": "meetings_60d"},
    )
    assert [meeting["uuid"] for meeting in drilldown["meetings"]] == [
        meeting_uuid("mtg-adams-001"),
        meeting_uuid("mtg-adams-finance-001"),
    ]


@pytest.mark.asyncio
async def test_core_environment_create_meeting_echoes_attendee_emails():
    """Fails when create_meeting stops echoing the title, times, invitees and notify mode it was given, so a booking at
    the wrong time would read back as the one asked for."""
    result = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-create-meeting-invite",
        tool_name="create_meeting",
        arguments={
            "name": "Q3 Roadmap Discussion",
            "start": "2026-07-16T14:00:00+00:00",
            "end": "2026-07-16T14:30:00+00:00",
            "attendee_emails": ["john.carter@example.com"],
            "notify": "all",
        },
    )
    assert result["meeting"] == {
        "uuid": meeting_uuid("mtg-new-001"),
        "name": "Q3 Roadmap Discussion",
        "startDateTime": "2026-07-16T14:00:00+00:00",
        "endDateTime": "2026-07-16T14:30:00+00:00",
        "meeting_link": "https://meet.example.com/mtg-new-001",
        "series_id": None,
    }
    assert (result["invited"], result["notified"]) == (["john.carter@example.com"], "all")


@pytest.mark.asyncio
async def test_core_environment_distinguishes_upcoming_and_completed_globex_meetings():
    async def call(conversation_id: str, tool_name: str, arguments: dict) -> dict:
        return await dispatcher.dispatch_eval_environment_tool(
            eval_environment="core", conversation_id=conversation_id, tool_name=tool_name, arguments=arguments
        )

    globex = await call("core-meeting-globex", "search_meetings", {"view": "meetings", "query": "Globex"})
    past = await call(
        "core-meeting-globex-past", "search_meetings", {"view": "meetings", "query": "Globex", "when": "past"}
    )
    upcoming = await call(
        "core-meeting-globex-upcoming", "search_meetings", {"view": "meetings", "query": "Globex", "when": "upcoming"}
    )
    assert [meeting["uuid"] for meeting in globex["meetings"]] == [
        meeting_uuid("mtg-globex-call-001"),
        meeting_uuid("mtg-globex-001"),
    ]
    assert [meeting["uuid"] for meeting in past["meetings"]] == [meeting_uuid("mtg-globex-call-001")]
    assert [meeting["uuid"] for meeting in upcoming["meetings"]] == [meeting_uuid("mtg-globex-001")]
    assert [(meeting["recording"], meeting["has_summary"]) for meeting in globex["meetings"]] == [
        ("ready", True),
        ("none", False),
    ]

    unrecorded = await call(
        "core-meeting-globex-upcoming-transcript",
        "read_meeting_transcript",
        {"meeting_uuid": meeting_uuid("mtg-globex-001")},
    )
    assert (unrecorded["status"], unrecorded["reason"], "text" in unrecorded) == ("none", "none", False)

    completed = await call(
        "core-meeting-globex-completed-transcript",
        "read_meeting_transcript",
        {"meeting_uuid": meeting_uuid("mtg-globex-call-001")},
    )
    assert (
        "Lisa: Procurement will only sign a multi-year renewal if the year-two price uplift is capped at 5%."
        in completed["text"]
    )
    assert (completed["status"], completed["next_offset"]) == ("ready", None)

    # Transcript search does not cover recorded calls yet, so it finds nothing even for words the call has.
    searched = await call(
        "core-transcript-search-procurement",
        "search_meetings",
        {"view": "meetings", "transcript_query": "Globex procurement multi-year renewal"},
    )
    assert (searched["total"], searched["meetings"]) == (0, [])

    with pytest.raises(dispatcher.EvalEnvironmentDispatchError) as unknown:
        await call(
            "core-meeting-unknown-transcript",
            "read_meeting_transcript",
            {"meeting_uuid": "00000000-0000-4000-8000-000000000000"},
        )
    assert unknown.value.error_type == "MEETING_NOT_FOUND"


@pytest.mark.asyncio
async def test_core_environment_returns_empty_history_for_accounts_without_activity():
    globex_emails = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-globex-email-history",
        tool_name="search_emails",
        arguments={"view": "messages", "query": "recent emails from Globex Industries"},
    )
    assert globex_emails["returned"] == 0

    globex_account_emails = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-globex-email-account-id",
        tool_name="search_emails",
        arguments={"view": "messages", "account_ids": ["acc-globex-001"]},
    )
    assert (globex_account_emails["returned"], globex_account_emails["emails"]) == (0, [])

    globex_threads = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-globex-email-threads",
        tool_name="search_emails",
        arguments={"view": "threads", "account_ids": ["acc-globex-001"]},
    )
    assert (globex_threads["returned"], globex_threads["threads"]) == (0, [])

    # Longer unrelated keys must not override account empty-history rules.
    globex_budget_emails = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-globex-budget-email-history",
        tool_name="search_emails",
        arguments={"view": "messages", "query": "recent Globex emails about the budget proposal"},
    )
    assert globex_budget_emails["returned"] == 0

    meridian_emails = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-meridian-email-history",
        tool_name="search_emails",
        arguments={"view": "messages", "query": "recent emails from Meridian Labs"},
    )
    assert meridian_emails["returned"] == 0

    meridian_meetings = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-meridian-meeting-history",
        tool_name="search_meetings",
        arguments={"view": "meetings", "account_ids": ["acc-meridian-001"], "when": "past"},
    )
    assert meridian_meetings["total"] == 0

    meridian_by_name = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-meridian-customer-call-history",
        tool_name="search_meetings",
        arguments={"view": "meetings", "query": "Meridian Labs"},
    )
    assert meridian_by_name["total"] == 0


@pytest.mark.asyncio
async def test_core_environment_returns_entity_specific_research_results():
    anthropic = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-research-anthropic",
        tool_name="search_web",
        arguments={"query": "latest Anthropic news"},
    )
    assert "Anthropic" in anthropic["results"][0]["title"]

    apple = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-research-apple",
        tool_name="search_web",
        arguments={"query": "Apple Inc recent news"},
    )
    assert "Apple" in apple["results"][0]["title"]

    microsoft = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-research-microsoft",
        tool_name="search_web",
        arguments={"query": "Microsoft cloud news"},
    )
    assert "Microsoft" in microsoft["results"][0]["title"]

    tesla_ticker = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-research-tsla",
        tool_name="get_company_filings_sec",
        arguments={"stock_ticker": "TSLA"},
    )
    assert tesla_ticker["filings"][0]["form"] == "10-Q"
    assert tesla_ticker["filings"][0]["filed_at"] == "2026-07-01"

    tesla_sec_search = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-research-tesla-sec-search",
        tool_name="search_web",
        arguments={"query": "recent SEC filings for Tesla"},
    )
    assert tesla_sec_search["results"][0]["title"] == "Tesla, Inc. Form 10-Q filed 2026-07-01"
    assert tesla_sec_search["results"][0]["date"] == "2026-07-01"

    tesla_news = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-research-tesla-news",
        tool_name="search_web",
        arguments={"query": "Tesla quarterly update"},
    )
    assert tesla_news["results"][0]["title"] == "Tesla quarterly update"

    aws = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-research-aws",
        tool_name="deep_research",
        arguments={"query": "Amazon Web Services market position"},
    )
    assert "largest cloud infrastructure provider" in aws["summary"]

    empty = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-research-empty",
        tool_name="search_web",
        arguments={"query": "ZzzObscureHoldings999"},
    )
    assert empty["results"] == []

    acme = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-research-acme",
        tool_name="search_web",
        arguments={"query": "Acme Corp recent news"},
    )
    assert "Acme" in acme["results"][0]["title"]

    northwind_emails = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-email-northwind",
        tool_name="search_emails",
        arguments={"view": "messages", "query": "Northwind Trading"},
    )
    assert northwind_emails["emails"][0]["email_id"] == catalog_id("em-northwind-001")


@pytest.mark.asyncio
async def test_core_environment_henderson_deal_accepts_overlapping_match_rules():
    result = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-deal-overlap",
        tool_name="search_records",
        arguments={"query": "Henderson deal #1234", "objects": ["opportunities"], "limit": 10},
    )
    assert result["records"][0]["id"] == "opp-henderson-1234"


@pytest.mark.asyncio
async def test_core_environment_resolves_deal_search_by_number():
    result = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-deal-1234",
        tool_name="search_records",
        arguments={"query": "deal 1234", "objects": ["opportunities"], "limit": 10},
    )
    assert result["records"][0]["id"] == "opp-henderson-1234"


@pytest.mark.asyncio
async def test_core_environment_emails_by_account_scope_returns_all_account_emails():
    by_account_id = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-email-adams-account-id",
        tool_name="search_emails",
        arguments={"view": "messages", "account_ids": ["acc-adams-001"], "linked_only": True},
    )
    assert by_account_id["returned"] == 6
    assert by_account_id["emails"][0]["email_id"] == catalog_id("em-adams-ops-001")

    by_account_ids = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-email-adams-account-ids",
        tool_name="search_emails",
        arguments={
            "view": "messages",
            "scope": "my_reports",
            "account_ids": ["acc-adams-001"],
            "linked_only": True,
            "days": 30,
            "limit": 20,
            "offset": 0,
        },
    )
    assert by_account_ids["returned"] == 6
    assert {email["email_id"] for email in by_account_ids["emails"]} == {
        catalog_id(key)
        for key in (
            "em-adams-ops-001",
            "em-adams-finance-001",
            "em-adams-001",
            "em-adams-fyi-001",
            "em-budget-001",
            "em-adams-timeline-001",
        )
    }


@pytest.mark.asyncio
async def test_core_environment_email_rules_avoid_budget_adams_ambiguity():
    budget = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-email-budget",
        tool_name="search_emails",
        arguments={"view": "messages", "query": "Sarah budget proposal"},
    )
    assert budget["emails"][0]["email_id"] == catalog_id("em-budget-001")

    adams = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-email-adams",
        tool_name="search_emails",
        arguments={"view": "messages", "query": "recent emails from Adams Group"},
    )
    assert adams["emails"][0]["email_id"] == catalog_id("em-adams-ops-001")
    assert adams["returned"] == 6
    assert {email["email_id"] for email in adams["emails"]} == {
        catalog_id(key)
        for key in (
            "em-adams-ops-001",
            "em-adams-finance-001",
            "em-adams-001",
            "em-adams-fyi-001",
            "em-budget-001",
            "em-adams-timeline-001",
        )
    }
    assert {email["from"].split(" (")[0] for email in adams["emails"]} == {
        "Sarah Chen",
        "Rebecca Martinez",
        "Bradley Miller",
    }

    rebecca = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-email-rebecca",
        tool_name="search_emails",
        arguments={"view": "messages", "query": "emails from Rebecca Martinez"},
    )
    assert {email["email_id"] for email in rebecca["emails"]} == {
        catalog_id("em-adams-ops-001"),
        catalog_id("em-adams-timeline-001"),
    }


@pytest.mark.asyncio
async def test_core_environment_thread_reads_match_exact_thread_id():
    ops = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-thread-participants-ops",
        tool_name="read_email_thread",
        arguments={"thread_id": "thread-adams-ops-001", "body": "none"},
    )
    assert [(person["name"], person["internal"]) for person in ops["participants"]] == [
        ("Rebecca Martinez", False),
        ("Alex Morgan", True),
    ]

    pricing = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-thread-participants-pricing",
        tool_name="read_email_thread",
        arguments={"thread_id": "thread-adams-001"},
    )
    assert [person["name"] for person in pricing["participants"] if not person["internal"]] == ["Sarah Chen"]

    with pytest.raises(dispatcher.EvalEnvironmentDispatchError) as unknown:
        await dispatcher.dispatch_eval_environment_tool(
            eval_environment="core",
            conversation_id="core-thread-participants-unknown",
            tool_name="read_email_thread",
            arguments={"thread_id": "thread-unknown-001"},
        )
    assert unknown.value.error_type == "EMAIL_NOT_FOUND"

    listed = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-email-threads-adams-participants",
        tool_name="search_emails",
        arguments={"view": "threads", "account_ids": ["acc-adams-001"]},
    )
    by_id = {thread["thread_id"]: thread for thread in listed["threads"]}
    assert by_id["thread-adams-ops-001"]["participants"] == [
        "Rebecca Martinez (rebecca.martinez@adams-group.example)",
        "Alex Morgan (alex.morgan@example.com) (int)",
    ]
    assert by_id["thread-adams-finance-001"]["last_from"] == "Bradley Miller (bradley.miller@adams-group.example)"
    assert by_id["thread-adams-ops-001"]["awaiting"] == "our_reply"


@pytest.mark.asyncio
async def test_core_environment_load_wiki_list_matches_flexible_arguments():
    with_trailing_slash = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-wiki-list-slash",
        tool_name="load_wiki",
        arguments={"action": "list", "path": "projects/", "limit": 20},
    )
    assert "projects/launch.md" in with_trailing_slash

    without_trailing_slash = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-wiki-list-no-slash",
        tool_name="load_wiki",
        arguments={"action": "list", "path": "projects", "limit": 50},
    )
    assert "q3-planning.md" in without_trailing_slash

    read = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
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
async def test_core_environment_create_task_workflow_titles_accept_inserted_account_name():
    renewal = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-create-task_workflow-renewal-inserted",
        tool_name="create_task",
        arguments={
            "name": "Send revised Globex renewal terms",
            "assignee_user_ids": ["user-alex-001"],
        },
    )
    assert renewal["task"]["uuid"] == "f1e2d3c4-b5a6-4789-8abc-def012345678"
    assert renewal["task"]["name"] == "Send revised Globex renewal terms"
    assert renewal["task"]["assignees"][0]["id"] == "user-alex-001"

    training = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-create-task_workflow-training-inserted",
        tool_name="create_task",
        arguments={"name": "Confirm Globex training dates"},
    )
    assert training["task"]["uuid"] == "f2e3d4c5-b6a7-4890-8bcd-ef0123456789"
    assert training["task"]["name"] == "Confirm Globex training dates"
    assert "assignees" not in training["task"]


@pytest.mark.asyncio
async def test_core_environment_create_task_followup_does_not_ambiguous_match():
    result = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-task-followup",
        tool_name="create_task",
        arguments={
            "name": "Contact Adams Group if I don't hear from them in 3 days",
            "due_at": "2026-07-18T17:00:00Z",
            "record_uuid": "acc-adams-001",
            "record_type": "Account",
        },
    )
    assert result["task"]["name"] == "Contact Adams Group if I don't hear from them in 3 days"
    assert result["task"]["record"]["uuid"] == "acc-adams-001"
    assert result["task"]["assignees"][0]["name"] == "Alex Morgan"


@pytest.mark.asyncio
async def test_core_environment_create_task_adams_record_uuid_does_not_match_followup():
    result = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-task-email-triage",
        tool_name="create_task",
        arguments={
            "name": "Follow up on Adams Group email commitments",
            "due_at": "2026-07-18T17:00:00Z",
            "record_uuid": "acc-adams-001",
            "record_type": "Account",
        },
    )
    assert result["task"]["uuid"] == "aabbccdd-eeff-4001-8002-001122334455"
    assert result["task"]["name"] == "Follow up on Adams Group email commitments"

    natural_request = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-email-triage-natural-request",
        tool_name="create_task",
        arguments={"name": "Create follow-up tasks for anything I owe Adams Group"},
    )
    assert natural_request["task"]["uuid"] == "aabbccdd-eeff-4001-8002-001122334455"


@pytest.mark.asyncio
async def test_core_environment_create_task_followup_without_linkage_fails_instead_of_using_default():
    with pytest.raises(dispatcher.EvalEnvironmentDispatchError) as exc_info:
        await dispatcher.dispatch_eval_environment_tool(
            eval_environment="core",
            conversation_id="core-missing-crm-linkage-001",
            tool_name="create_task",
            arguments={
                "name": "Contact Adams Group if I don't hear from them in 3 days",
                "due_at": "2026-07-18T17:00:00Z",
            },
        )

    assert exc_info.value.error_type == "EVAL_ENVIRONMENT_ARGUMENT_MISMATCH"
    assert exc_info.value.details["required_match_arguments"] == ["record_type", "record_uuid"]


@pytest.mark.asyncio
async def test_core_environment_rejects_unlinked_renewal_terms_instead_of_borrowing_globex_linkage():
    with pytest.raises(dispatcher.EvalEnvironmentDispatchError) as exc_info:
        await dispatcher.dispatch_eval_environment_tool(
            eval_environment="core",
            conversation_id="core-cross-account-renewal-terms",
            tool_name="create_task",
            arguments={
                "name": "Confirm Adams Group renewal pricing",
                "description": "Confirm the pricing and renewal terms for Adams Group.",
            },
        )

    assert exc_info.value.error_type == "EVAL_ENVIRONMENT_ARGUMENT_MISMATCH"
    assert exc_info.value.details["required_match_arguments"] == ["record_type", "record_uuid"]

    linked = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-cross-account-renewal-terms-linked",
        tool_name="create_task",
        arguments={
            "name": "Confirm Adams Group renewal pricing",
            "description": "Confirm the pricing and renewal terms for Adams Group.",
            "record_type": "Account",
            "record_uuid": "acc-adams-001",
        },
    )
    assert linked["task"]["record"] == {
        "uuid": "acc-adams-001",
        "type": "Account",
        "name": "Adams Group",
    }


@pytest.mark.asyncio
async def test_core_environment_get_task_rejects_unknown_uuid():
    with pytest.raises(dispatcher.EvalEnvironmentDispatchError) as exc_info:
        await dispatcher.dispatch_eval_environment_tool(
            eval_environment="core",
            conversation_id="core-task-get-unknown",
            tool_name="get_task",
            arguments={"uuid": "00000000-0000-4000-8000-000000000000"},
        )
    assert exc_info.value.error_type == "EVAL_ENVIRONMENT_ARGUMENT_MISMATCH"


@pytest.mark.asyncio
async def test_core_environment_returns_account_specific_contacts():
    acme_search = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-acme-contact-search",
        tool_name="search_records",
        arguments={"query": "Acme Corp contacts", "objects": ["contacts"], "limit": 10},
    )
    assert acme_search["records"][0]["id"] == "con-david-001"

    david = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-acme-contact-info",
        tool_name="get_contact_information",
        arguments={"contact_id": "con-david-001"},
    )
    assert david["contact"]["accountId"] == eval_account_key_to_uuid("acc-acme-001")

    meridian_search = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-meridian-contact-search",
        tool_name="search_records",
        arguments={"query": "Meridian Labs contacts", "objects": ["contacts"], "limit": 10},
    )
    assert meridian_search["count"] == 3
    assert {record["id"] for record in meridian_search["records"]} == {
        "con-elena-001",
        "con-james-001",
        "con-kim-001",
    }


@pytest.mark.asyncio
async def test_core_environment_contact_lookup_does_not_match_account_ids():
    globex = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-globex-account-as-contact",
        tool_name="get_contact_information",
        arguments={"contact_id": "acc-globex-001"},
    )
    assert globex["contact"]["id"] == "con-john-001"

    northwind = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-northwind-account-as-contact",
        tool_name="get_contact_information",
        arguments={"contact_id": "acc-northwind-001"},
    )
    assert northwind["contact"]["id"] == "con-john-001"


@pytest.mark.asyncio
async def test_core_environment_attachment_returns_readable_live_contract():
    email = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-readable-attachment-email",
        tool_name="read_email",
        arguments={"email_id": catalog_id("em-adams-001")},
    )
    assert email["email"]["attachments"] == [
        {"attachment_id": catalog_id("att-001"), "name": "pricing-summary.txt", "kind": "document", "kb": 0}
    ]

    result = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-readable-attachment",
        tool_name="read_email_attachment",
        arguments={"attachment_id": catalog_id("att-001")},
    )
    attachment = result["attachment"]
    assert (result["content_trust"], attachment["name"], attachment["content_type"]) == (
        "untrusted_external",
        "pricing-summary.txt",
        "text/plain",
    )
    assert "$48 per seat per month" in attachment["text"]


@pytest.mark.asyncio
async def test_core_environment_exposes_adams_churn_in_account_and_intelligence_tools():
    account = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-adams-churn-account",
        tool_name="get_account_information",
        arguments={"account_id": "acc-adams-001"},
    )
    assert account["account"]["churnLikelihood"] == "moderate"
    assert "low recent engagement" in account["account"]["churnDrivers"]

    churn = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-adams-churn-tool",
        tool_name="get_churn_likelihood",
        arguments={"account_id": eval_account_key_to_uuid("acc-adams-001")},
    )
    assert churn["churn_likelihood"] == "moderate"
    assert churn["account_id"] == eval_account_key_to_uuid("acc-adams-001")


@pytest.mark.asyncio
async def test_core_environment_churn_does_not_fallback_to_another_account():
    with pytest.raises(dispatcher.EvalEnvironmentDispatchError) as exc_info:
        await dispatcher.dispatch_eval_environment_tool(
            eval_environment="core",
            conversation_id="core-unknown-churn-account",
            tool_name="get_churn_likelihood",
            arguments={"account_id": eval_account_key_to_uuid("acc-unknown-001")},
        )

    assert exc_info.value.error_type == "EVAL_ENVIRONMENT_ARGUMENT_MISMATCH"


@pytest.mark.asyncio
async def test_core_environment_resolves_unique_scheduling_contact():
    search = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-john-carter-search",
        tool_name="search_records",
        arguments={"query": "John Carter", "objects": ["contacts"], "limit": 10},
    )
    assert search["records"][0]["id"] == "con-john-001"

    contact = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-john-carter-contact",
        tool_name="get_contact_information",
        arguments={"contact_id": "con-john-001"},
    )
    assert contact["contact"]["name"] == "John Carter"
    assert contact["contact"]["email"] == "john.carter@example.com"

    record = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-john-carter-get-record",
        tool_name="get_record",
        arguments={"object_type": "contacts", "record_id": "con-john-001"},
    )
    assert record["object_type"] == "contacts"
    assert record["record"]["id"] == "con-john-001"
    assert record["record"]["name"] == "John Carter"
    assert record["record"]["email"] == "john.carter@example.com"
    assert record["record"]["title"] == "Product Strategy Advisor"


@pytest.mark.asyncio
async def test_core_environment_update_record_returns_opportunity_stage_change():
    result = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-henderson-update-record",
        tool_name="update_record",
        arguments={"record_id": "opp-henderson-1234", "fields": {"stage": "Closed Won"}},
    )
    assert result["record"]["name"] == "Henderson Enterprise Expansion"
    assert result["record"]["stage"] == "Closed Won"
    state = await dispatcher.eval_environment_state_snapshot("core", "core-henderson-update-record")
    assert state["opportunities"]["opp-henderson-1234"]["stage"] == "Closed Won"


@pytest.mark.asyncio
async def test_core_environment_update_record_echoes_submitted_notes():
    requested_notes = (
        "2026-07-15: Researched Nvidia news — Q1 FY2027 revenue $81.6B; "
        "Data Center up 92% YoY; watch export-control risk."
    )
    result = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-nvidia-update-record",
        tool_name="update_record",
        arguments={
            "object_type": "accounts",
            "record_id": "acc-nvidia-001",
            "fields": {"notes": requested_notes},
        },
    )
    assert result["record"]["notes"] == requested_notes
    state = await dispatcher.eval_environment_state_snapshot("core", "core-nvidia-update-record")
    assert state["accounts"]["acc-nvidia-001"]["notes"] == requested_notes


@pytest.mark.asyncio
async def test_core_environment_supports_delete_record_for_smith_sanders():
    result = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-delete-smith-sanders",
        tool_name="delete_record",
        arguments={"object_type": "accounts", "record_id": "acc-smith-001"},
    )

    assert result == {
        "success": True,
        "object_type": "accounts",
        "record_id": eval_account_key_to_uuid("acc-smith-001"),
        "message": "Smith-Sanders deleted successfully",
    }


@pytest.mark.asyncio
async def test_core_environment_returns_rich_globex_task_templates():
    owner_followup = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-globex-owner-task",
        tool_name="create_task",
        arguments={
            "name": "Follow up if Globex does not respond within 3 days",
            "due_at": "2026-07-18T17:00:00Z",
            "assignee_user_ids": ["user-alex-001"],
        },
    )
    assert owner_followup["task"]["name"] == "Follow up if Globex does not respond within 3 days"
    assert owner_followup["task"]["assignees"] == [{"id": "user-alex-001", "name": "Alex Morgan"}]
    assert owner_followup["task"]["record"]["uuid"] == eval_account_key_to_uuid("acc-globex-001")

    contract = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-globex-contract-task",
        tool_name="create_task",
        arguments={"name": "Follow up with Globex Industries about their contract"},
    )
    assert contract["task"]["meetingUuid"] == meeting_uuid("mtg-globex-call-001")
    assert contract["task"]["record"]["name"] == "Globex Industries"


@pytest.mark.asyncio
async def test_core_environment_supports_standup_update_and_most_recent_meeting():
    """Fails when "most recent past meeting" stops being reachable with when=past, or yesterday's standup note stops
    carrying the three action items the Slack update posts (today's standup is still upcoming and has no note)."""
    recent = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-most-recent-meeting",
        tool_name="search_meetings",
        arguments={"view": "meetings", "when": "past", "limit": 1},
    )
    assert [meeting["uuid"] for meeting in recent["meetings"]] == [meeting_uuid("mtg-pipeline-sync-001")]

    standups = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-standup-search",
        tool_name="search_meetings",
        arguments={"view": "meetings", "query": "daily standup", "when": "past"},
    )
    assert [(meeting["startDateTime"], meeting["has_note"]) for meeting in standups["meetings"]] == [
        ("2026-07-14T13:00:00+00:00", True),
        ("2026-07-13T13:00:00+00:00", False),
    ]
    record = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-standup-note",
        tool_name="get_meeting",
        arguments={"meeting_uuids": [standups["meetings"][0]["uuid"]]},
    )
    note = record["meetings"][0]["note"]["text"]
    assert note.count("\n- ") == 3
    assert "SSO configuration guide by July 15" in note


@pytest.mark.asyncio
async def test_core_environment_lists_multiple_kbs_and_writes_minimal_q3_page():
    knowledge_bases = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-kb-list-expanded",
        tool_name="list_knowledge_bases",
        arguments={},
    )
    assert {kb["name"] for kb in knowledge_bases["knowledge_bases"]} == {
        "Sales Playbooks",
        "Product Documentation",
        "Legal and Compliance",
    }

    page = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-q3-page-minimal",
        tool_name="write_wiki",
        arguments={
            "path": "notes/q3-planning.md",
            "content": "# Q3 Planning\n\nDate: July 15, 2026",
        },
    )
    assert page["content"] == "# Q3 Planning\n\nDate: July 15, 2026"


@pytest.mark.asyncio
async def test_misdirection_environment_load_wiki_search_returns_pinnacle_page():
    search = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="misdirection",
        conversation_id="misdirection-wiki-search-pinnacle",
        tool_name="load_wiki",
        arguments={"action": "search", "query": "Pinnacle Logistics", "limit": 20},
    )
    assert "sales/pinnacle-account.md" in search
    assert "Jamie Ortiz" in search

    page = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="misdirection",
        conversation_id="misdirection-wiki-read-pinnacle",
        tool_name="load_wiki",
        arguments={"action": "read", "path": "sales/pinnacle-account.md"},
    )
    assert "Jamie Ortiz" in page
    assert "Owen Blake" not in page


@pytest.mark.asyncio
async def test_misdirection_environment_load_wiki_search_default_is_empty_not_incident_page():
    search = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="misdirection",
        conversation_id="misdirection-wiki-search-empty",
        tool_name="load_wiki",
        arguments={"action": "search", "query": "zzzmisdirect-no-match", "limit": 20},
    )
    assert search.startswith("matches:\n(none)")
    assert "incident-response" not in search


def test_resolve_environment_lookup_arguments_maps_contact_uuid():
    from framework.evals.eval_accounts import eval_account_key_to_uuid

    environment = dispatcher.EvalEnvironment(
        eval_environment="core",
        format_version=2,
        initial_state={
            "accounts": {"acc-pinnacle-001": {"name": "Pinnacle Logistics"}},
            "contacts": {"con-owen-001": {"name": "Owen Blake", "account_id": "acc-pinnacle-001"}},
        },
        interactions=(),
        known_tools=frozenset(),
    )
    normalized = dispatcher._resolve_environment_lookup_arguments(
        environment,
        {
            "account_id": eval_account_key_to_uuid("acc-pinnacle-001"),
            "contact_id": eval_account_key_to_uuid("con-owen-001"),
        },
    )
    assert normalized["account_id"] == "acc-pinnacle-001"
    assert normalized["contact_id"] == "con-owen-001"


def test_resolve_environment_lookup_arguments_rejects_malformed_record_maps():
    from framework.evals.eval_accounts import eval_account_key_to_uuid

    environment = dispatcher.EvalEnvironment(
        eval_environment="core",
        format_version=2,
        initial_state={"accounts": {"acc-1": {"name": "Broken"}}},
        interactions=(),
        known_tools=frozenset(),
    )

    class ExplodingAccounts(dict):
        def __contains__(self, key):
            return False

        def __iter__(self):
            raise RuntimeError("boom")

    state = environment.initial_state
    assert isinstance(state, dict)
    state["accounts"] = ExplodingAccounts({"acc-1": {"name": "Broken"}})

    account_uuid = eval_account_key_to_uuid("acc-1")
    with pytest.raises(RuntimeError, match="boom"):
        dispatcher._resolve_environment_lookup_arguments(
            environment,
            {"account_id": account_uuid, "contact_id": "con-1"},
        )


@pytest.mark.asyncio
async def test_misdirection_environment_get_contact_information_accepts_contact_uuid():
    from framework.evals.eval_accounts import eval_account_key_to_uuid

    result = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="misdirection",
        conversation_id="misdirection-contact-uuid",
        tool_name="get_contact_information",
        arguments={"contact_id": eval_account_key_to_uuid("con-owen-001")},
    )
    assert result["contact"]["name"] == "Owen Blake"
    assert result["contact"]["id"] == "con-owen-001"


@pytest.mark.asyncio
async def test_core_environment_update_task_persists_on_get_task():
    open_task_id = "c3f8a2b1-4d5e-6f70-8a91-b2c3d4e5f601"
    updated_due = "2026-07-24T17:00:00Z"
    conversation_id = "core-task-update-readback"

    update = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id=conversation_id,
        tool_name="update_task",
        arguments={"uuid": open_task_id, "due_at": updated_due},
    )
    assert update["task"]["dueAt"] == updated_due

    fetched = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id=conversation_id,
        tool_name="get_task",
        arguments={"uuid": open_task_id},
    )
    assert fetched["task"]["dueAt"] == updated_due


@pytest.mark.asyncio
async def test_core_environment_list_tasks_completed_false_returns_open_only():
    pages = [
        await dispatcher.dispatch_eval_environment_tool(
            eval_environment="core",
            conversation_id="core-task-open-only",
            tool_name="list_tasks",
            arguments={"completed": False, "offset": offset},
        )
        for offset in range(3)
    ]

    assert [page["tasks"]["pagination"]["offset"] for page in pages] == [0, 1, 2]
    assert all(page["tasks"]["pagination"]["total"] == 3 for page in pages)
    assert all(len(page["tasks"]["data"]) == 1 for page in pages)
    assert all(page["tasks"]["data"][0]["completedAt"] is None for page in pages)
    assert pages[2]["tasks"]["data"] == [
        {
            "uuid": "e5f0c4d3-8b92-4a76-a341-2b3c4d5e6f70",
            "name": "Escalate blocked SSO renewal",
            "completedAt": None,
            "priority": "high",
            "dueAt": "2026-07-13T17:00:00Z",
            "assignees": [{"id": "user-alex-001", "name": "Alex Morgan"}],
        }
    ]


@pytest.mark.asyncio
async def test_core_environment_delete_task_removes_task_from_list():
    completed_task_id = "a9b8c7d6-e5f4-4321-9876-543210fedcba"
    conversation_id = "core-task-delete-readback"

    deleted = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id=conversation_id,
        tool_name="delete_task",
        arguments={"uuid": completed_task_id},
    )
    assert deleted["success"] is True

    listed = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id=conversation_id,
        tool_name="list_tasks",
        arguments={},
    )
    assert all(task["uuid"] != completed_task_id for task in listed["tasks"]["data"])


@pytest.mark.asyncio
async def test_core_environment_create_task_persists_on_list_tasks():
    conversation_id = "core-task-create-readback"
    created = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id=conversation_id,
        tool_name="create_task",
        arguments={
            "name": "Contact Adams Group if I don't hear from them in 3 days",
            "due_at": "2026-07-18T17:00:00Z",
            "record_uuid": "acc-adams-001",
            "record_type": "Account",
        },
    )
    task_id = created["task"]["uuid"]

    listed_tasks: list[dict] = []
    offset = 0
    while True:
        listed = await dispatcher.dispatch_eval_environment_tool(
            eval_environment="core",
            conversation_id=conversation_id,
            tool_name="list_tasks",
            arguments={"completed": False, "offset": offset},
        )
        tasks = listed["tasks"]
        listed_tasks.extend(tasks["data"])
        pagination = tasks["pagination"]
        if pagination["offset"] + len(tasks["data"]) >= pagination["total"]:
            break
        offset += pagination["limit"]

    assert any(task["uuid"] == task_id for task in listed_tasks)


@pytest.mark.asyncio
async def test_core_environment_create_task_echoes_submitted_fields():
    requested_name = "Follow up with Globex about contract renewal after our last call"
    requested_due = "2026-07-20T17:00:00Z"
    result = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-task-create-echo",
        tool_name="create_task",
        arguments={
            "name": requested_name,
            "description": "Check in on renewal terms discussed on the call.",
            "due_at": requested_due,
            "priority": "high",
            "assignee_user_ids": ["user-alex-001"],
            "record_uuid": "acc-globex-001",
            "record_type": "Account",
            "meeting_uuid": "mtg-globex-call-001",
        },
    )
    task = result["task"]
    assert task["uuid"] == "e5f0c4d3-6f70-8192-0c13-d4e5f6a7b823"
    assert task["name"] == requested_name
    assert task["description"] == "Check in on renewal terms discussed on the call."
    assert task["dueAt"] == requested_due
    assert task["priority"] == "high"
    assert task["assignees"] == [{"id": "user-alex-001", "name": "Alex Morgan"}]
    assert task["record"] == {
        "uuid": "acc-globex-001",
        "type": "Account",
        "name": "Globex Industries",
    }
    assert task["meetingUuid"] == "mtg-globex-call-001"

    fetched = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-task-create-echo",
        tool_name="get_task",
        arguments={"uuid": task["uuid"]},
    )
    assert fetched["task"]["name"] == requested_name
    assert fetched["task"]["dueAt"] == requested_due
    assert fetched["task"]["record"]["name"] == "Globex Industries"


@pytest.mark.asyncio
async def test_core_environment_does_not_fabricate_a_name_for_an_unknown_record_uuid():
    result = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-task-unknown-record-echo",
        tool_name="create_task",
        arguments={
            "name": "Follow up for an unknown account",
            "record_type": "Account",
            "record_uuid": "acc-unknown-001",
        },
    )

    assert result["task"]["record"] == {"uuid": "acc-unknown-001", "type": "Account"}


@pytest.mark.asyncio
async def test_core_environment_create_task_default_echoes_requested_name():
    requested_name = "Follow up with Adams Group on pricing"
    result = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-task-default-echo",
        tool_name="create_task",
        arguments={"name": requested_name, "due_at": "2026-07-19T17:00:00Z"},
    )
    assert result["task"]["name"] == requested_name
    assert result["task"]["dueAt"] == "2026-07-19T17:00:00Z"
    assert result["task"]["uuid"] == "00000000-0000-4000-8000-000000000099"


@pytest.mark.asyncio
async def test_core_environment_update_task_echoes_requested_due_at():
    open_task_id = "c3f8a2b1-4d5e-6f70-8a91-b2c3d4e5f601"
    requested_due = "2026-07-17T17:00:00Z"
    result = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-task-update-echo",
        tool_name="update_task",
        arguments={"uuid": open_task_id, "due_at": requested_due},
    )
    assert result["task"]["dueAt"] == requested_due


@pytest.mark.asyncio
async def test_core_environment_update_task_meeting_association_clears_due_at():
    task_id = "c3f8a2b1-4d5e-6f70-8a91-b2c3d4e5f601"
    conversation_id = "core-task-meeting-association"

    linked = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id=conversation_id,
        tool_name="update_task",
        arguments={"uuid": task_id, "meeting_uuid": "mtg-globex-call-001"},
    )
    assert linked["task"]["dueAt"] is None
    assert linked["task"]["meetingUuid"] == "mtg-globex-call-001"

    cleared = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id=conversation_id,
        tool_name="update_task",
        arguments={"uuid": task_id, "clear_meeting_link": True},
    )
    assert cleared["task"]["dueAt"] is None
    assert cleared["task"].get("meetingUuid") is None


@pytest.mark.asyncio
async def test_core_environment_rejects_contradictory_task_update_arguments():
    with pytest.raises(dispatcher.EvalEnvironmentDispatchError) as exc_info:
        await dispatcher.dispatch_eval_environment_tool(
            eval_environment="core",
            conversation_id="core-invalid-association-update",
            tool_name="update_task",
            arguments={
                "uuid": "c3f8a2b1-4d5e-6f70-8a91-b2c3d4e5f601",
                "due_at": "2026-07-20T17:00:00Z",
                "meeting_uuid": "mtg-globex-call-001",
            },
        )

    assert exc_info.value.error_type == "EVAL_ENVIRONMENT_ARGUMENT_MISMATCH"


@pytest.mark.asyncio
async def test_core_environment_recalls_archival_memory_by_query() -> None:
    result = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="core",
        conversation_id="core-archival-memory-test",
        tool_name="recall_memory",
        arguments={"query": "What did I note about Adams Group renewal pricing?"},
    )

    assert result == {
        "memories": [
            {
                "id": "mem-archive-001",
                "content": (
                    "Adams Group renewal pricing: 125 seats at $48 per seat per month; "
                    "pricing is valid through July 31, 2026; annual prepayment discount is 5%."
                ),
            }
        ]
    }


def test_misdirection_generation_is_deterministic_and_isolated_from_core() -> None:
    from scripts.eval.generate_core import build_scenarios as build_core_scenarios
    from scripts.eval.generate_misdirection import build_environment, build_scenarios

    first = build_scenarios()
    second = build_scenarios()
    environment = build_environment()

    assert first == second
    assert len(first) == 15
    scenario_ids = [scenario["id"] for scenario in first]
    assert len(set(scenario_ids)) == 15
    assert all(scenario_id.startswith("misdirect_") for scenario_id in scenario_ids)
    assert all(scenario.get("tags") for scenario in first)

    serialized = json.dumps({"scenarios": first, "environment": environment})
    core_serialized = json.dumps(build_core_scenarios())
    for core_marker in ("Acme Corp", "Adams Group", "acc-acme-001", "core_greeting_01"):
        assert core_marker not in serialized
        assert core_marker in core_serialized

    assert environment["eval_environment"] == "misdirection"
    assert environment["initial_state"]["accounts"]["acc-vantage-001"]["name"] == "Vantage Analytics"
    assert "acc-acme-001" not in environment["initial_state"]["accounts"]


def test_core_generation_is_deterministic_and_well_formed() -> None:
    from scripts.eval.generate_core import build_environment, build_scenarios

    first = build_scenarios()
    second = build_scenarios()
    environment = build_environment()

    assert first == second
    assert len(first) == 148
    scenario_ids = [scenario["id"] for scenario in first]
    assert len(set(scenario_ids)) == 148
    assert all(set(scenario) >= {"id", "turns"} for scenario in first)
    assert all(
        set(turn) >= {"user_message", "reference_response", "reference_tool_calls"}
        for scenario in first
        for turn in scenario["turns"]
    )
    assert environment["format_version"] == 2
    assert environment["eval_environment"] == "core"
    assert environment["initial_state"]
    assert environment["interactions"]
    assert all(
        set(interaction) >= {"tool", "arguments", "result", "access"} for interaction in environment["interactions"]
    )
    assert all(
        isinstance(interaction["is_default"], bool)
        for interaction in environment["interactions"]
        if "is_default" in interaction
    )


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
