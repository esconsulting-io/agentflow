from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
import re

import pytest

from framework.evals import dispatcher
from framework.evals.context import fixture_scope, live_external_tool_scope
from framework.evals.fixture_accounts import fixture_account_key_to_uuid, normalize_eval_tool_args
from framework.evals.graphql_bridge import maybe_serve_fixture_graphql
from framework.evals.live_tools import EVAL_LIVE_EXTERNAL_TOOLS, is_live_external_tool
from framework.exceptions import ToolError
from framework.execution.runtime_context import RuntimeContext
from framework.services.graphql_client import GraphQLClient
from framework.tools.runtime_context import build_tool_runtime_context, tool_runtime_scope
from framework.tools.streaming import AwaitableToolStream
from framework.tools.tool import Tool, _next_event
from framework.utils.graphql_helper import execute_graphql

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_ACCOUNT_CONTEXT_QUERY = (
    "query GetAccountResearchContext($accountId: String!) "
    "{ synclyAccount(accountId: $accountId) { accountId accountName website } }"
)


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


def test_live_external_tool_allowlist_covers_research_tools():
    assert is_live_external_tool("search_web")
    assert is_live_external_tool("company_news")
    assert is_live_external_tool("get_company_filings_sec")
    assert is_live_external_tool("search_company_x_mentions")
    assert not is_live_external_tool("search_records")
    assert not is_live_external_tool("send_slack_message")
    assert len(EVAL_LIVE_EXTERNAL_TOOLS) == 11


def test_fixture_account_uuid_matches_syncly_account_id_pattern():
    from tools.research.account_research._contracts import ACCOUNT_ID_PATTERN

    for account_key in ("acc-nvidia-001", "acc-acme-001", "acc-adams-001"):
        canonical_uuid = fixture_account_key_to_uuid(account_key)
        assert re.fullmatch(ACCOUNT_ID_PATTERN, canonical_uuid) is not None


@pytest.mark.asyncio
async def test_core_fixture_set_still_uses_live_external_research_tools():
    called = False

    async def live_search_web(query: str) -> dict[str, list]:
        nonlocal called
        called = True
        return {"results": [{"title": "Live result", "url": "https://example.com", "snippet": query}]}

    tool = Tool(
        name="search_web",
        description="test",
        func=live_search_web,
        strict_runtime_contract=True,
    )
    events = await _events(
        tool,
        context=RuntimeContext(eval_fixture_set="core"),
        conversation_id="core-live-search",
        input={"query": "anthropic news"},
    )

    assert called is True
    assert events[1].content["results"][0]["title"] == "Live result"


@pytest.mark.asyncio
async def test_non_core_fixture_set_still_uses_live_external_research_tools():
    called = False

    async def live_search_web(query: str) -> dict[str, list]:
        nonlocal called
        called = True
        return {"results": [{"title": "Live result", "url": "https://example.com", "snippet": query}]}

    tool = Tool(
        name="search_web",
        description="test",
        func=live_search_web,
        strict_runtime_contract=True,
    )
    events = await _events(
        tool,
        context=RuntimeContext(eval_fixture_set="demo"),
        conversation_id="demo-live-search",
        input={"query": "anthropic news"},
    )

    assert called is True
    assert events[1].content["results"][0]["title"] == "Live result"


@pytest.mark.asyncio
async def test_get_cached_result_still_runs_live_during_fixture_eval():
    called = False

    async def live_get_cached_result(cache_id: str) -> dict[str, str]:
        nonlocal called
        called = True
        return {"source": cache_id}

    tool = Tool(
        name="get_cached_result",
        description="test",
        func=live_get_cached_result,
        strict_runtime_contract=True,
    )
    events = await _events(
        tool,
        context=RuntimeContext(eval_fixture_set="misdirection"),
        conversation_id="misdirection-cached-result",
        input={"cache_id": "cr_test123"},
    )

    assert called is True
    assert events[1].content["source"] == "cr_test123"


@pytest.mark.asyncio
async def test_misdirection_fixture_set_stubs_live_external_research_tools():
    called = False

    async def live_search_web(query: str) -> dict[str, list]:
        nonlocal called
        called = True
        raise AssertionError("live tool must not run")

    tool = Tool(
        name="search_web",
        description="test",
        func=live_search_web,
        strict_runtime_contract=True,
    )
    events = await _events(
        tool,
        context=RuntimeContext(eval_fixture_set="misdirection"),
        conversation_id="misdirection-stubbed-search",
        input={"query": "pinnacle logistics bankruptcy"},
    )

    assert called is False
    assert "bankruptcy" in events[1].content["results"][0]["title"].lower()


@pytest.mark.asyncio
async def test_misdirection_fixture_company_news_matches_canonical_account_uuid():
    account_uuid = fixture_account_key_to_uuid("acc-pinnacle-001")
    result = await dispatcher.dispatch_fixture_tool(
        fixture_set="misdirection",
        conversation_id="misdirection-company-news-uuid",
        tool_name="company_news",
        arguments={"account_id": account_uuid},
    )
    assert result["company"] == "Pinnacle Logistics"
    assert "bankruptcy" in result["articles"][0]["headline"].lower()


@pytest.mark.asyncio
async def test_non_live_tool_still_uses_fixtures_when_fixture_set_active():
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
        strict_runtime_contract=True,
    )
    events = await _events(
        tool,
        context=RuntimeContext(eval_fixture_set="demo"),
        conversation_id="fixture-read",
        input={"action": "read", "path": "projects/launch.md"},
    )

    assert called is False
    assert "Finalize release notes" in events[1].content


@pytest.mark.asyncio
async def test_company_news_graphql_bridge_resolves_fixture_account():
    runtime = build_tool_runtime_context(
        call_id="call-company-news",
        conversation_id="company-news-conv",
        request_context=RuntimeContext(eval_fixture_set="core"),
    )
    with fixture_scope("core"), live_external_tool_scope("company_news"), tool_runtime_scope(runtime):
        result = await maybe_serve_fixture_graphql(
            "GetAccountResearchContext",
            {"accountId": "acc-nvidia-001"},
            tool_name="company_news",
        )

    assert result == {
        "synclyAccount": {
            "accountId": fixture_account_key_to_uuid("acc-nvidia-001"),
            "accountName": "Nvidia",
            "website": None,
        }
    }


@pytest.mark.asyncio
async def test_company_news_graphql_bridge_noops_cache_and_writeback():
    with fixture_scope("core"), live_external_tool_scope("company_news"):
        field_lookup = await maybe_serve_fixture_graphql(
            "FieldByName",
            {"name": "company_news", "objectType": "accounts"},
            tool_name="company_news",
        )
        field_value = await maybe_serve_fixture_graphql(
            "GetFieldObjectValue",
            {"input": {"fieldUuid": "field-1", "objectType": "accounts", "objectUuid": "acc-acme-001"}},
            tool_name="company_news",
        )
        writeback = await maybe_serve_fixture_graphql(
            "UpsertGeneratedAccountField",
            {
                "input": {
                    "accountId": "acc-acme-001",
                    "fieldName": "company_news",
                    "value": "{}",
                    "generatedAt": "2026-07-21T00:00:00+00:00",
                }
            },
            tool_name="company_news",
        )

    assert field_lookup == {"fieldByName": None}
    assert field_value == {"getFieldObjectValue": None}
    assert writeback == {
        "upsertGeneratedAccountField": {
            "success": True,
            "accountId": "acc-acme-001",
            "fieldName": "company_news",
            "generatedAt": "2026-07-21T00:00:00+00:00",
        }
    }


@pytest.mark.asyncio
async def test_get_fixture_account_snapshot_returns_none_for_invalid_fixture_set():
    result = await dispatcher.get_fixture_account_snapshot(
        fixture_set="does-not-exist",
        conversation_id="conv",
        account_id="acc-acme-001",
    )
    assert result is None


@pytest.mark.asyncio
async def test_get_fixture_account_snapshot_resolves_canonical_uuid():
    canonical_uuid = fixture_account_key_to_uuid("acc-nvidia-001")
    result = await dispatcher.get_fixture_account_snapshot(
        fixture_set="core",
        conversation_id="uuid-lookup-conv",
        account_id=canonical_uuid,
    )
    assert result == {
        "name": "Nvidia",
        "health_flag": "Green",
        "owner": "Alex Morgan",
        "_fixture_account_key": "acc-nvidia-001",
    }


def test_normalize_company_news_args_maps_fixture_account_key_to_uuid():
    normalized = normalize_eval_tool_args("company_news", {"account_id": "acc-nvidia-001"})
    assert normalized["account_id"] == fixture_account_key_to_uuid("acc-nvidia-001")


def test_normalize_churn_likelihood_args_maps_fixture_account_key_to_uuid():
    normalized = normalize_eval_tool_args("get_churn_likelihood", {"account_id": "acc-adams-001"})
    assert normalized["account_id"] == fixture_account_key_to_uuid("acc-adams-001")


@pytest.mark.asyncio
async def test_tool_run_normalizes_fixture_account_id_before_schema_validation():
    from tools.research.account_research import churn_likelihood

    events = await _events(
        churn_likelihood.get_churn_likelihood.get(),
        context=RuntimeContext(eval_fixture_set="core"),
        conversation_id="core-churn-tool-run",
        input={"account_id": "acc-adams-001"},
    )

    assert events[1].content["account_id"] == fixture_account_key_to_uuid("acc-adams-001")
    assert events[1].content["churn_likelihood"] == "moderate"


@pytest.mark.asyncio
async def test_live_external_tool_scope_persists_through_execute_create_task():
    from framework.evals.context import active_live_external_tool

    observed: list[str | None] = []

    async def live_search_web(query: str) -> dict[str, list]:
        observed.append(active_live_external_tool())
        return {"results": [{"title": "scoped", "url": "https://example.com", "snippet": "ok"}]}

    tool = Tool(
        name="search_web",
        description="test",
        func=live_search_web,
        strict_runtime_contract=True,
    )
    events = await _events(
        tool,
        context=RuntimeContext(eval_fixture_set="demo"),
        conversation_id="execute-task-scope-conv",
        input={"query": "anthropic"},
    )

    assert observed == ["search_web"]
    assert events[1].content["results"][0]["title"] == "scoped"


@pytest.mark.asyncio
async def test_live_external_tool_scope_survives_drive_with_progress_anext_polling():
    """Mirror _drive_with_progress_emission's create_task(__anext__) polling."""
    from framework.evals.context import active_live_external_tool
    from framework.models.executable import EventMetadata, ExecutionContext

    observed: list[str | None] = []

    async def live_search_web(query: str) -> dict[str, list]:
        observed.append(active_live_external_tool())
        return {"results": [{"title": "scoped", "url": "https://example.com", "snippet": query}]}

    tool = Tool(
        name="search_web",
        description="test",
        func=live_search_web,
        strict_runtime_contract=True,
    )
    runtime = build_tool_runtime_context(
        call_id="call-anext-poll",
        conversation_id="anext-poll-conv",
        request_context=RuntimeContext(eval_fixture_set="core"),
    )
    context = ExecutionContext(
        call_id=runtime.execution.call_id,
        parent_call_id=runtime.execution.parent_call_id,
        root_call_id=runtime.execution.root_call_id,
        metadata=EventMetadata(),
        cancellation_token=runtime.cancellation_token,
    )
    validated_args = tool._parse_and_validate_input({"query": "nvidia"}, eval_fixture_set="core")
    collected = []
    work_iter = tool._drive_with_progress_emission(validated_args, context, runtime)
    next_work_task: asyncio.Task | None = asyncio.create_task(_next_event(work_iter))
    try:
        while next_work_task is not None:
            try:
                event = await next_work_task
            except StopAsyncIteration:
                break
            collected.append(event)
            next_work_task = asyncio.create_task(_next_event(work_iter))
    finally:
        if next_work_task is not None and not next_work_task.done():
            next_work_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await next_work_task
        with contextlib.suppress(Exception):
            await work_iter.aclose()

    assert observed == ["search_web"]
    result_events = [event for event in collected if getattr(event, "content", None)]
    assert result_events[0].content["results"][0]["title"] == "scoped"


@pytest.mark.asyncio
async def test_live_external_tool_scope_persists_through_stream_consumption():
    from framework.evals.context import active_live_external_tool

    observed: list[str | None] = []

    def streaming_company_news(account_id: str, force_refresh: bool = False) -> AwaitableToolStream:
        async def _stream():
            observed.append(active_live_external_tool())
            yield {"summary": "live stream result", "account_id": account_id}

        return AwaitableToolStream(_stream)

    tool = Tool(
        name="company_news",
        description="test",
        func=streaming_company_news,
        strict_runtime_contract=True,
    )
    events = await _events(
        tool,
        context=RuntimeContext(eval_fixture_set="demo"),
        conversation_id="stream-scope-conv",
        input={"account_id": "acc-nvidia-001"},
    )

    assert observed == ["company_news"]
    assert events[1].content["summary"] == "live stream result"
    assert events[1].content["account_id"] == fixture_account_key_to_uuid("acc-nvidia-001")


@pytest.mark.asyncio
async def test_streaming_company_news_graphql_bridge_stays_active_during_fixture_eval(monkeypatch):
    from framework.evals.context import active_live_external_tool

    observed: list[tuple[str | None, str | None]] = []

    async def fake_account_snapshot(**kwargs):
        return {
            "name": "Nvidia",
            "health_flag": "Green",
            "owner": "Alex Morgan",
            "_fixture_account_key": "acc-nvidia-001",
        }

    monkeypatch.setattr(
        "framework.evals.graphql_bridge.get_fixture_account_snapshot",
        fake_account_snapshot,
    )

    def streaming_company_news(account_id: str, force_refresh: bool = False) -> AwaitableToolStream:
        async def _stream():
            bridge_result = await maybe_serve_fixture_graphql(
                "GetAccountResearchContext",
                {"accountId": account_id},
                tool_name="company_news",
            )
            syncly_account = (bridge_result or {}).get("synclyAccount") or {}
            company_name = syncly_account.get("accountName")
            observed.append((active_live_external_tool(), company_name))
            yield {"summary": company_name}

        return AwaitableToolStream(_stream)

    tool = Tool(
        name="company_news",
        description="test",
        func=streaming_company_news,
        strict_runtime_contract=True,
    )
    events = await _events(
        tool,
        context=RuntimeContext(eval_fixture_set="demo"),
        conversation_id="stream-bridge-conv",
        input={"account_id": "acc-nvidia-001"},
    )

    assert observed == [("company_news", "Nvidia")]
    assert events[1].content["summary"] == "Nvidia"


@pytest.mark.asyncio
async def test_live_company_news_accepts_fixture_account_key():
    called_with: dict[str, str] = {}

    async def live_company_news(account_id: str, force_refresh: bool = False) -> dict[str, str]:
        called_with["account_id"] = account_id
        return {"summary": "live"}

    tool = Tool(
        name="company_news",
        description="test",
        func=live_company_news,
        strict_runtime_contract=True,
    )
    events = await _events(
        tool,
        context=RuntimeContext(eval_fixture_set="demo"),
        conversation_id="company-news-live",
        input={"account_id": "acc-nvidia-001"},
    )

    assert called_with["account_id"] == fixture_account_key_to_uuid("acc-nvidia-001")
    assert events[1].content["summary"] == "live"


@pytest.mark.asyncio
async def test_get_fixture_account_snapshot_returns_deep_copy():
    first = await dispatcher.get_fixture_account_snapshot(
        fixture_set="core",
        conversation_id="snapshot-conv",
        account_id="acc-nvidia-001",
    )
    assert first is not None
    first["name"] = "mutated"

    second = await dispatcher.get_fixture_account_snapshot(
        fixture_set="core",
        conversation_id="snapshot-conv",
        account_id="acc-nvidia-001",
    )
    assert second == {
        "name": "Nvidia",
        "health_flag": "Green",
        "owner": "Alex Morgan",
        "_fixture_account_key": "acc-nvidia-001",
    }


def test_load_world_rejects_missing_required_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fixture_set = "invalid-shape"
    world_dir = tmp_path / fixture_set
    world_dir.mkdir()
    (world_dir / "world.v1.json").write_text(
        json.dumps(
            {
                "format_version": 2,
                "fixture_set": fixture_set,
                "initial_state": {},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(dispatcher, "_FIXTURE_ROOT", tmp_path)
    with pytest.raises(ValueError, match="missing required keys"):
        dispatcher._load_world(fixture_set)


@pytest.mark.asyncio
async def test_execute_graphql_uses_company_news_bridge_before_business_egress(monkeypatch):
    graphql = GraphQLClient()
    graphql._profiles["default"] = type("Profile", (), {"base_url": "https://business.invalid", "bearer_token": "x"})()
    called = False

    async def fake_get_graphql_client():
        nonlocal called
        called = True
        return graphql

    monkeypatch.setattr("framework.utils.graphql_helper.get_graphql_client", fake_get_graphql_client)

    runtime = build_tool_runtime_context(
        call_id="call-bridge",
        conversation_id="bridge-conv",
        request_context=RuntimeContext(eval_fixture_set="core"),
    )

    with fixture_scope("core"), live_external_tool_scope("company_news"), tool_runtime_scope(runtime):
        result = await execute_graphql(
            "GetAccountResearchContext",
            _ACCOUNT_CONTEXT_QUERY,
            {"accountId": "acc-acme-001"},
            tool_name="company_news",
        )

    assert called is False
    assert result["synclyAccount"]["accountName"] == "Acme Corp"


@pytest.mark.asyncio
async def test_business_egress_still_blocks_unhandled_graphql_during_live_external_tool():
    graphql = GraphQLClient()
    graphql._profiles["default"] = type("Profile", (), {"base_url": "https://business.invalid", "bearer_token": "x"})()

    with (
        fixture_scope("core"),
        live_external_tool_scope("search_web"),
        pytest.raises(ToolError, match="Live business-system network access"),
    ):
        await graphql.execute("FixtureQuery", "query FixtureQuery { ok }", idempotent=True)
