from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
from pathlib import Path
from typing import Annotated

from pydantic import Field
import pytest

from framework.evals import dispatcher
from framework.evals.eval_accounts import eval_account_key_to_uuid
from framework.execution.runtime_context import RuntimeContext
from framework.tools.runtime_context import build_tool_runtime_context
from framework.tools.streaming import AwaitableToolStream
from framework.tools.tool import Tool, _next_event
from tests.unit.framework.eval_environment_test_support import install_in_memory_eval_environment_dispatcher

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture(autouse=True)
def _reset_environment_runtime(monkeypatch: pytest.MonkeyPatch):
    dispatcher.reset_eval_environment_runtime_for_testing()
    install_in_memory_eval_environment_dispatcher(monkeypatch)
    yield
    dispatcher.reset_eval_environment_runtime_for_testing()


async def _events(tool: Tool, *, context: RuntimeContext, conversation_id: str, input: dict):
    runtime = build_tool_runtime_context(
        call_id=f"call-{conversation_id}",
        conversation_id=conversation_id,
        request_context=context,
    )
    return [event async for event in tool.run(input=input, runtime=runtime)]


@pytest.mark.asyncio
async def test_core_eval_environment_stubs_live_external_research_tools():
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
        context=RuntimeContext(eval_environment="core"),
        conversation_id="core-stubbed-search",
        input={"query": "anthropic news"},
    )

    assert called is False
    assert events[1].content["results"][0]["title"] == "Anthropic announces Claude 4 research preview"


@pytest.mark.asyncio
async def test_non_core_eval_environment_still_uses_live_external_research_tools():
    called = False

    async def live_search_web(query: str) -> dict[str, list]:
        nonlocal called
        from framework.evals.context import guard_business_egress

        guard_business_egress(boundary="test_live_search", operation=query)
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
        context=RuntimeContext(eval_environment="demo"),
        conversation_id="demo-live-search",
        input={"query": "anthropic news"},
    )

    assert called is True
    assert events[1].content["results"][0]["title"] == "Live result"


@pytest.mark.asyncio
async def test_registered_tools_mix_live_calculator_with_mocked_wiki():
    importlib.import_module("tools.basic.calculator")
    importlib.import_module("tools.wiki.wiki_tools")

    from framework.registry import tool_registry

    calculator = tool_registry.get_tool("calculator")
    load_wiki = tool_registry.get_tool("load_wiki")
    assert calculator is not None
    assert load_wiki is not None

    context = RuntimeContext(eval_environment="demo")
    live_events = await _events(
        calculator,
        context=context,
        conversation_id="mixed-live-mock-tools",
        input={"number1": 27, "number2": 14, "operator": "*"},
    )
    mock_events = await _events(
        load_wiki,
        context=context,
        conversation_id="mixed-live-mock-tools",
        input={
            "action": "read",
            "path": "projects/launch.md",
            "query": None,
            "cursor": None,
            "limit": 20,
        },
    )

    assert live_events[1].content == "Result: 378"
    assert "Finalize release notes" in mock_events[1].content


@pytest.mark.asyncio
async def test_get_cached_result_still_runs_live_during_environment_eval():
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
        context=RuntimeContext(eval_environment="misdirection"),
        conversation_id="misdirection-cached-result",
        input={"cache_id": "cr_test123"},
    )

    assert called is True
    assert events[1].content["source"] == "cr_test123"


@pytest.mark.asyncio
async def test_search_current_conversation_still_runs_live_during_environment_eval():
    called = False

    async def live_search_current_conversation(query: str) -> str:
        nonlocal called
        called = True
        return f"live context for {query}"

    tool = Tool(
        name="search_current_conversation",
        description="test",
        func=live_search_current_conversation,
        strict_runtime_contract=True,
    )
    events = await _events(
        tool,
        context=RuntimeContext(eval_environment="core"),
        conversation_id="core-current-conversation-search",
        input={"query": "Globex"},
    )

    assert called is True
    assert events[1].content == "live context for Globex"


@pytest.mark.asyncio
async def test_current_conversation_link_still_runs_live_during_environment_eval():
    called = False

    async def live_get_current_conversation_link(label: str) -> dict[str, str]:
        nonlocal called
        called = True
        return {"label": label, "source": "live"}

    tool = Tool(
        name="get_current_conversation_link",
        description="test",
        func=live_get_current_conversation_link,
        strict_runtime_contract=True,
    )
    events = await _events(
        tool,
        context=RuntimeContext(eval_environment="core"),
        conversation_id="core-current-conversation-link",
        input={"label": "Open conversation"},
    )

    assert called is True
    assert events[1].content == {"label": "Open conversation", "source": "live"}


@pytest.mark.asyncio
async def test_unmocked_read_conversation_uses_live_storage():
    called = False

    async def live_read_conversation(
        target_conversation_id: str,
        from_seq: int | None = None,
        limit: int = 50,
    ) -> str:
        nonlocal called
        called = True
        return f"live conversation {target_conversation_id}"

    tool = Tool(
        name="read_conversation",
        description="test",
        func=live_read_conversation,
        strict_runtime_contract=True,
    )
    events = await _events(
        tool,
        context=RuntimeContext(eval_environment="core"),
        conversation_id="core-read-conversation",
        input={"target_conversation_id": "conv-adams-001"},
    )

    assert called is True
    assert events[1].content == "live conversation conv-adams-001"


@pytest.mark.asyncio
async def test_misdirection_eval_environment_stubs_live_external_research_tools():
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
        context=RuntimeContext(eval_environment="misdirection"),
        conversation_id="misdirection-stubbed-search",
        input={"query": "pinnacle logistics bankruptcy"},
    )

    assert called is False
    assert "bankruptcy" in events[1].content["results"][0]["title"].lower()


@pytest.mark.asyncio
async def test_misdirection_environment_company_news_matches_canonical_account_uuid():
    account_uuid = eval_account_key_to_uuid("acc-pinnacle-001")
    result = await dispatcher.dispatch_eval_environment_tool(
        eval_environment="misdirection",
        conversation_id="misdirection-company-news-uuid",
        tool_name="company_news",
        arguments={"account_id": account_uuid},
    )
    assert result["company"] == "Pinnacle Logistics"
    assert "bankruptcy" in result["articles"][0]["headline"].lower()


@pytest.mark.asyncio
async def test_non_live_tool_still_uses_environment_data_when_eval_environment_active():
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
        context=RuntimeContext(eval_environment="demo"),
        conversation_id="environment-read",
        input={"action": "read", "path": "projects/launch.md"},
    )

    assert called is False
    assert "Finalize release notes" in events[1].content


_UUID_V4_PATTERN = r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"


def _record_dispatched_arguments(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    dispatched: list[dict] = []
    in_memory_dispatch = dispatcher.dispatch_eval_environment_tool

    async def recording_dispatch(**kwargs):
        dispatched.append(kwargs["arguments"])
        return await in_memory_dispatch(**kwargs)

    monkeypatch.setattr(dispatcher, "dispatch_eval_environment_tool", recording_dispatch)
    return dispatched


@pytest.mark.asyncio
async def test_environment_account_key_satisfies_a_uuid_pattern_account_id_and_reaches_the_mock(
    monkeypatch: pytest.MonkeyPatch,
):
    """Fails when an environment key is only mapped for a hand-listed tool: the UUID contract rejects it."""
    dispatched = _record_dispatched_arguments(monkeypatch)

    async def get_account_information(account_id: Annotated[str, Field(pattern=_UUID_V4_PATTERN)]) -> dict:
        raise AssertionError("live tool must not run")

    tool = Tool(
        name="get_account_information",
        description="test",
        func=get_account_information,
        strict_runtime_contract=True,
    )
    events = await _events(
        tool,
        context=RuntimeContext(eval_environment="core"),
        conversation_id="core-account-information-uuid",
        input={"account_id": "acc-adams-001"},
    )

    assert dispatched == [{"account_id": eval_account_key_to_uuid("acc-adams-001")}]
    assert events[1].content["account"]["id"] == "acc-adams-001"


@pytest.mark.asyncio
async def test_environment_account_key_stays_raw_for_an_account_id_without_a_pattern(
    monkeypatch: pytest.MonkeyPatch,
):
    """Fails when environment keys are rewritten for tools whose schema accepts the key as declared."""
    dispatched = _record_dispatched_arguments(monkeypatch)

    async def get_account_information(account_id: str) -> dict:
        raise AssertionError("live tool must not run")

    tool = Tool(
        name="get_account_information",
        description="test",
        func=get_account_information,
        strict_runtime_contract=True,
    )
    events = await _events(
        tool,
        context=RuntimeContext(eval_environment="core"),
        conversation_id="core-account-information-raw",
        input={"account_id": "acc-adams-001"},
    )

    assert dispatched == [{"account_id": "acc-adams-001"}]
    assert events[1].content["account"]["id"] == "acc-adams-001"


@pytest.mark.asyncio
async def test_live_external_tool_scope_persists_through_execute_create_task():
    from framework.evals.context import active_live_tool

    observed: list[str | None] = []

    async def live_search_web(query: str) -> dict[str, list]:
        observed.append(active_live_tool())
        return {"results": [{"title": "scoped", "url": "https://example.com", "snippet": "ok"}]}

    tool = Tool(
        name="search_web",
        description="test",
        func=live_search_web,
        strict_runtime_contract=True,
    )
    events = await _events(
        tool,
        context=RuntimeContext(eval_environment="demo"),
        conversation_id="execute-task-scope-conv",
        input={"query": "anthropic"},
    )

    assert observed == ["search_web"]
    assert events[1].content["results"][0]["title"] == "scoped"


@pytest.mark.asyncio
async def test_live_external_tool_scope_survives_drive_with_progress_anext_polling():
    """Mirror _drive_with_progress_emission's create_task(__anext__) polling."""
    from framework.evals.context import active_live_tool
    from framework.models.executable import EventMetadata, ExecutionContext

    observed: list[str | None] = []

    async def live_search_web(query: str) -> dict[str, list]:
        observed.append(active_live_tool())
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
        request_context=RuntimeContext(eval_environment="demo"),
    )
    context = ExecutionContext(
        call_id=runtime.execution.call_id,
        parent_call_id=runtime.execution.parent_call_id,
        root_call_id=runtime.execution.root_call_id,
        metadata=EventMetadata(),
        cancellation_token=runtime.cancellation_token,
    )
    validated_args = tool._parse_and_validate_input({"query": "nvidia"}, eval_environment="demo")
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
    from framework.evals.context import active_live_tool

    observed: list[str | None] = []

    def streaming_company_news(account_id: str, force_refresh: bool = False) -> AwaitableToolStream:
        async def _stream():
            observed.append(active_live_tool())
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
        context=RuntimeContext(eval_environment="demo"),
        conversation_id="stream-scope-conv",
        input={"account_id": "acc-nvidia-001"},
    )

    assert observed == ["company_news"]
    assert events[1].content["summary"] == "live stream result"
    assert events[1].content["account_id"] == "acc-nvidia-001"


@pytest.mark.asyncio
async def test_unmocked_company_news_receives_eval_account_key_unchanged():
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
        context=RuntimeContext(eval_environment="demo"),
        conversation_id="company-news-live",
        input={"account_id": "acc-nvidia-001"},
    )

    assert called_with["account_id"] == "acc-nvidia-001"
    assert events[1].content["summary"] == "live"


def test_load_environment_rejects_missing_required_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    eval_environment = "invalid-shape"
    environment_dir = tmp_path / eval_environment
    environment_dir.mkdir()
    (environment_dir / "ENVIRONMENT.json").write_text(
        json.dumps(
            {
                "format_version": 2,
                "eval_environment": eval_environment,
                "initial_state": {},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(dispatcher, "_ENVIRONMENT_ROOT", tmp_path)
    with pytest.raises(ValueError, match="missing required keys"):
        dispatcher._load_environment(eval_environment)
