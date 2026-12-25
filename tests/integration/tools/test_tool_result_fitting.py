"""Real tool results must fit the model budget and page back exactly, whatever their shape.

Each case runs a native tool through ``ToolExecutor``, persists its response to
PostgreSQL, fits the live tool message for a model, and pages the stored value
back through ``get_cached_result``. A controlled context window exercises
the 10% token budget with small payloads, including all retrieval metadata.

Regressions guarded: JSON escaping and container/separator overhead pushing a
fitted message or page past the budget, tool data that looks like a framework
envelope (legacy v1 or malformed) crashing or hijacking the refit, refits that
lose original lengths or artifact IDs, previews that slice records, and pages
that skip or repeat list items or object keys.
"""

from contextlib import asynccontextmanager
from datetime import timedelta
import json
import os
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, text

from agentflow_core.agents.conversation_memory import ConversationMemoryManager
from agentflow_core.agents.response_write_fences import bind_response_root, standalone_conversation_writer
from agentflow_core.agents.tool_executor import ToolExecutor
from agentflow_core.bundled.tools.memory.memory_tools import recall_memory
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.chat_runs.agent_chat_runtime import settle_conversation_run
from agentflow_core.context.tool_context import clear_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import MemoryMutationData
from agentflow_core.database.connection import get_database, resolved_tenant_name, set_current_tenant
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.first_party.builtins.cached_result import get_cached_result
from agentflow_core.memory.store import MemoryStore
from agentflow_core.memory_policy import MemoryPolicy
from agentflow_core.models.executable import EventType, ExecutionContext
from agentflow_core.tool_results.response_content import format_tool_response_content
from agentflow_core.tool_results.result_bounding import (
    SEARCH_MATCHED_VALUES_CHARS,
    count_tool_message_tokens,
    dumps_tool_message,
    fit_tool_messages_to_model,
    tool_result_budget_tokens,
)
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.tools.tool import Tool
from agentflow_core.tools.tool_manager import ToolManager
from agentflow_core.utils.async_tasks import drain_background_tasks
from agentflow_core.utils.datetime_utils import utc_now_naive
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]
TENANT = os.getenv("TENANT", "contoso")
EXECUTION_MODEL = "anthropic/claude-sonnet-4-5"
MODEL = EXECUTION_MODEL
BUDGET = 2_000


@pytest.fixture(autouse=True)
def _small_result_budget(monkeypatch):
    monkeypatch.setattr(
        "agentflow_core.tool_results.result_bounding.get_model_context_window", lambda _model: BUDGET * 10
    )


class _Executed:
    def __init__(self, *, call_id: str, live: dict[str, Any], output: Any, runtime: Any) -> None:
        self.call_id = call_id
        self.live = live
        self.output = output
        self.runtime = runtime

    def fitted(self) -> str:
        [message] = fit_tool_messages_to_model([self.live], model=MODEL)
        content = message["content"]
        assert count_tool_message_tokens(message, model=MODEL) <= BUDGET
        assert fit_tool_messages_to_model([self.live], model=MODEL) == [message]
        return content

    async def page(self, **arguments: Any) -> dict[str, Any]:
        events = [
            event
            async for event in get_cached_result.get().run(
                {"cache_id": self.call_id, **arguments}, runtime=self.runtime
            )
        ]
        assert [event.content for event in events if event.type == EventType.ERROR] == []
        [page] = [event.content for event in events if event.type == EventType.DELTA]
        assert (
            count_tool_message_tokens(
                {
                    "role": "tool",
                    "name": "get_cached_result",
                    "tool_call_id": self.runtime.execution.call_id,
                    "content": dumps_tool_message(page),
                },
                model=MODEL,
            )
            <= BUDGET
        )
        return page


@asynccontextmanager
async def _executed(
    payload: Any = None,
    *,
    call_id: str | None = None,
    execution_model: str = EXECUTION_MODEL,
    tool: Tool | None = None,
    request_context: RuntimeContext | None = None,
    arguments: dict[str, Any] | None = None,
):
    """Run a native tool returning ``payload`` and expose its live, persisted, and paged forms."""
    set_current_tenant(TENANT)
    tenant = resolved_tenant_name()
    assert tenant is not None
    set_current_tenant(tenant)
    agent = await AgentDefinitionStore(await get_database()).get_agent_by_name("MainAgent")
    assert agent is not None
    principal = set_full_context_fixture(
        None, tenant, canonical_test_user_id("result-fitting-reader"), agent_id=agent.id
    )
    conversation = await ConversationService.create_conversation(
        owner_user_id=principal.user_id, agent_id=agent.id, title="Tool result fitting"
    )
    call_id = call_id or f"call_{uuid4().hex}"

    async def produce() -> Any:
        return payload

    selected_tool = (
        tool
        if tool is not None
        else Tool(name=f"payload_{uuid4().hex[:12]}", description="Return a fixed payload", func=produce)
    )
    name = selected_tool.name
    try:
        manager = ToolManager("MainAgent")
        manager.register_tool(selected_tool)
        context = ExecutionContext(
            call_id=f"root_{uuid4().hex}",
            conversation_id=conversation.id,
            tenant_id=tenant,
            user_id=principal.user_id,
            conversation_history=[],
            verbose=True,
        )
        context.root_call_id = context.call_id
        context.active_model = execution_model
        executor = ToolExecutor(
            tool_manager=manager,
            memory_manager=ConversationMemoryManager(),
            agent_name="MainAgent",
            agent_id=agent.id if tool is not None else None,
        )
        async with standalone_conversation_writer(
            conversation_id=conversation.id,
            call_id=context.call_id,
            parent_call_id=None,
            user_id=principal.user_id,
            message_id=None,
            agent_id=agent.id,
        ) as run:
            assert run is not None
            with bind_response_root(context.call_id):
                async for _ in executor.execute(
                    context=context,
                    request_context=request_context,
                    tool_calls=[
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": json.dumps(arguments if arguments is not None else {}),
                            },
                        }
                    ],
                ):
                    pass
                await drain_background_tasks()
                assert await settle_conversation_run(run_id=run.id, status="completed") is None
        persisted = await ConversationService.get_execution_response_by_call_id(conversation.id, call_id)
        assert persisted is not None and persisted.status == "completed", persisted
        live = next(
            message
            for message in context.conversation_history
            if message.get("role") == "tool" and message.get("tool_call_id") == call_id
        )
        assert live["content"] == format_tool_response_content(persisted)
        runtime = build_tool_runtime_context(
            call_id=f"hydrate_{uuid4().hex}",
            agent_id=agent.id,
            parent_call_id=context.call_id,
            root_call_id=context.root_call_id,
            conversation_id=conversation.id,
            tenant_id=tenant,
            user_id=principal.user_id,
            result_model=MODEL,
            result_budget_tokens=tool_result_budget_tokens(MODEL),
        )
        yield _Executed(call_id=call_id, live=live, output=persisted.output_data, runtime=runtime)
    finally:
        await drain_background_tasks()
        await ConversationService.delete_conversation(conversation.id)
        clear_context()
        set_current_tenant(None)


async def _page_text(executed: _Executed, path: str) -> str:
    recovered = ""
    start: int | None = 0
    while start is not None:
        page = await executed.page(path=path, start_char=start)
        recovered += page["text"]
        following = page["next_start_char"]
        assert following is None or following > start
        start = following
    return recovered


async def _page_items(executed: _Executed, path: str, offset: int = 0) -> list[Any]:
    recovered: list[Any] = []
    cursor: int | None = offset
    while cursor is not None:
        page = await executed.page(path=path, offset=cursor)
        assert page["returned_items"] > 0
        recovered.extend(page["items"])
        following = page["next_offset"]
        assert following is None or following > cursor
        cursor = following
    return recovered


@pytest.mark.asyncio
async def test_bounded_memory_listing_pages_back_every_authorized_fact():
    """Every policy-one DB page remains bounded, preserves scope, and survives model fitting without lost facts."""
    set_current_tenant(TENANT)
    database = await get_database()
    agent = await AgentDefinitionStore(database).get_agent_by_name("MainAgent")
    assert agent is not None
    owner = canonical_test_user_id("result-fitting-reader")
    contents = [f"Project Heronfield fact {index}: " + "reference " * 80 for index in range(12)]
    contents[0] = "Project Heronfield escaped fact: " + '\\"\n\t' * 780
    rows = (
        await MemoryStore(database).apply_memory_operations(
            owner, [MemoryMutationData(action="add", kind="archival", content=content) for content in contents]
        )
    ).rows
    agent_row = (
        await MemoryStore(database).create_memory(owner, "agent", agent.id, "core", "This agent's instruction")
    ).memory
    await MemoryStore(database).create_memory(
        owner, "user", None, "archival", "Expired project fact", valid_until=utc_now_naive() - timedelta(days=1)
    )
    await MemoryStore(database).create_memory(owner, "agent", str(uuid4()), "core", "Other agent's private instruction")
    await MemoryStore(database).create_memory(
        owner, "user", None, "core", "Other partition's fact", scope_partition_key="external:other"
    )
    await MemoryStore(database).create_memory(
        canonical_test_user_id("foreign-memory-reader"), "user", None, "core", "Other user fact"
    )
    fetched_rows = []

    def capture_rows(_conn, cursor, statement, _parameters, _context, _executemany):
        if "FROM memories" in statement:
            fetched_rows.append(cursor.rowcount)

    assert database.engine is not None
    event.listen(database.engine.sync_engine, "after_cursor_execute", capture_rows)
    try:
        memories = []
        cursor = ""
        fitted_pages = 0
        while True:
            async with _executed(
                tool=recall_memory.get(),
                arguments={"cursor": cursor},
                request_context=RuntimeContext(memory_enabled=True, memory_policy=MemoryPolicy(archival_limit=1)),
            ) as executed:
                fitted = json.loads(executed.fitted())
                if isinstance(fitted, dict):
                    assert fitted["tool_result_type"] == "tool_result_truncated_preview"
                    assert fitted["retrieval"]["cache_id"] == executed.call_id
                    recovered = json.loads(await _page_text(executed, ""))
                    fitted_pages += 1
                else:
                    recovered = json.loads(fitted)
            assert recovered["search"] == "list" and recovered["stored"] is True
            assert len(recovered["memories"]) == 1
            memories.extend(recovered["memories"])
            following = recovered["next_cursor"]
            assert recovered["truncated"] is (following is not None)
            if following is None:
                break
            cursor = following
        assert fitted_pages == 1
        assert {memory["id"] for memory in memories} == {row.id for row in [*rows, agent_row]}
        assert len(memories) == 13
        assert {memory["content"] for memory in memories} == {*contents, agent_row.content}
        assert fetched_rows == [2] * 12 + [1], "The DB must fetch at most the policy page plus one continuation row"
    finally:
        event.remove(database.engine.sync_engine, "after_cursor_execute", capture_rows)
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM memories WHERE owner_user_id = :owner"), {"owner": owner})
            await session.execute(
                text("DELETE FROM memories WHERE owner_user_id = :owner"),
                {"owner": canonical_test_user_id("foreign-memory-reader")},
            )
            await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value",
    [
        {"text": '\\"\n\t' * 8_000},
        {f"field_{i}": [i, None, True, {}] for i in range(1_000)},
        {"rows": [[{}, [], None, True, 123] for _ in range(1_000)]},
    ],
    ids=["escaped-text", "many-fields", "nested-containers"],
)
async def test_fitted_message_counts_escaping_containers_and_manifest(value):
    async with _executed(value) as executed:
        envelope = json.loads(executed.fitted())

    assert envelope["retrieval"]["cache_id"] == executed.call_id
    assert envelope["truncations"]
    assert executed.output == value


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True], ids=["root", "nested"])
async def test_escaped_text_pages_back_exactly(nested):
    text = '\\"\n\t' * 8_000
    value = {"text": text} if nested else text
    async with _executed(value) as executed:
        [cut] = json.loads(executed.fitted())["truncations"]
        recovered = await _page_text(executed, cut["path"])

    assert cut["path"] == ("text" if nested else "")
    assert recovered == text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"tool_result_schema_version": 1, "preview": {"status": "legacy"}, "retrieval": {"cache_id": "old"}},
        {"tool_result_schema_version": 2, "preview": {"status": "okay"}, "truncations": []},
        {"tool_result_schema_version": 2, "preview": {}, "truncations": [None]},
        {"tool_result_schema_version": 2, "preview": {}, "truncations": [{"path": "a", "kind": "text"}]},
    ],
    ids=["no-version", "legacy-v1", "empty-manifest", "null-entry", "entry-without-sizes"],
)
async def test_tool_data_shaped_like_an_envelope_is_fitted_as_data(fields):
    value = {"tool_result_type": "tool_result_truncated_preview", "data": "x" * 20_000, **fields}
    async with _executed(value) as executed:
        envelope = json.loads(executed.fitted())
        recovered = await _page_text(executed, "data")

    assert envelope["preview"]["tool_result_type"] == value["tool_result_type"]
    [data_cut] = [entry for entry in envelope["truncations"] if entry["path"] == "data"]
    assert data_cut["total_chars"] == len(value["data"])
    assert envelope["retrieval"]["cache_id"] == executed.call_id
    assert recovered == value["data"]


@pytest.mark.asyncio
@pytest.mark.parametrize("artifact_count", [3, 100])
@pytest.mark.parametrize("body_chars", [20_000, 500_000], ids=["raw-result", "stored-envelope"])
async def test_refit_preserves_artifact_ids_and_original_counts(artifact_count, body_chars):
    value = {"body": "x" * body_chars, "artifact_ids": [f"art_{i}_" + "a" * 100 for i in range(artifact_count)]}
    async with _executed(value) as executed:
        envelope = json.loads(executed.fitted())
        assert await _page_text(executed, "body") == value["body"]
        artifact_cuts = [entry for entry in envelope["truncations"] if entry["path"] == "artifact_ids"]
        remaining_ids = (
            await _page_items(executed, "artifact_ids", offset=artifact_cuts[0]["shown"]) if artifact_cuts else []
        )

    [body_cut] = [entry for entry in envelope["truncations"] if entry["path"] == "body"]
    assert body_cut["total_chars"] == body_chars
    if "body" in envelope["preview"]:
        assert body_cut["shown_chars"] == len(envelope["preview"]["body"])
    else:
        assert body_cut["shown_chars"] == 0
    visible_ids = envelope["artifact_ids"]
    assert visible_ids == value["artifact_ids"][: len(visible_ids)]
    if artifact_count == 3:
        assert visible_ids == value["artifact_ids"]
        assert artifact_cuts == []
    else:
        assert artifact_cuts == [
            {"path": "artifact_ids", "kind": "list", "shown": len(visible_ids), "total": artifact_count}
        ]
    assert visible_ids + remaining_ids == value["artifact_ids"]


@pytest.mark.asyncio
async def test_page_counts_an_escaped_path_and_a_long_source_id():
    key = "\\" * 500
    value = {key: "x" * 30_000}
    async with _executed(value, call_id="c" * 200) as executed:
        page = await executed.page(path=f"[{json.dumps(key)}]")

    assert page["next_start_char"] == len(page["text"])
    assert page["text"] == value[key][: page["next_start_char"]]


@pytest.mark.asyncio
async def test_list_preview_never_slices_an_oversized_first_record():
    value = {"records": [{"id": "first", "text": "x" * 20_000}, {"id": "second", "text": "small"}]}
    async with _executed(value) as executed:
        envelope = json.loads(executed.fitted())
        recovered = await _page_items(executed, "records")

    assert envelope["preview"]["records"] == []
    assert {"path": "records", "kind": "list", "shown": 0, "total": 2} in envelope["truncations"]
    assert recovered[1] == value["records"][1]
    assert recovered[0]["id"] == "first"


@pytest.mark.asyncio
@pytest.mark.parametrize("item", [10, "a", {}], ids=["two-digit-number", "one-character-text", "empty-object"])
@pytest.mark.parametrize("nested", [False, True], ids=["root", "nested"])
async def test_tiny_item_pages_count_separators_and_never_skip_an_item(item, nested):
    items = [item] * 5_000
    value = {"items": items} if nested else items
    async with _executed(value) as executed:
        recovered = await _page_items(executed, "items" if nested else "")

    assert recovered == items


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True], ids=["root", "nested"])
async def test_object_pages_enumerate_every_key_in_sorted_order(nested):
    fields = {str(UUID(int=index + 1)): index for index in reversed(range(1_000))}
    value = {"nested": fields} if nested else fields
    path = "nested" if nested else ""
    async with _executed(value) as executed:
        recovered: dict[str, int] = {}
        cursor: int | None = 0
        while cursor is not None:
            page = await executed.page(path=path, offset=cursor)
            assert page["kind"] == "object"
            assert page["total_keys"] == len(fields)
            assert page["returned_keys"] == len(page["value"]) > 0
            assert list(page["value"]) == sorted(fields)[cursor : cursor + page["returned_keys"]]
            assert not (recovered.keys() & page["value"].keys())
            recovered.update(page["value"])
            following = page["next_offset"]
            assert following is None or following > cursor
            cursor = following
        first = await executed.page(path=path, offset=0, limit=2)

    assert recovered == fields
    assert first["returned_keys"] == 2
    assert first["next_offset"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key_chars,nested,with_artifacts",
    [(1025, False, False), (1025, True, False), (20000, False, False), (1025, False, True), (1025, "object", True)],
)
async def test_long_object_keys_and_their_values_page_back_through_tool_invocation(key_chars, nested, with_artifacts):
    key = "z" * key_chars
    text = "x" * (600_000 - len("END_OF_DOCUMENT!")) + "END_OF_DOCUMENT!"
    fields = {key: text, "a": "first"}
    value = {"rows": [fields] if nested is True else fields} if nested else fields
    if with_artifacts:
        value["artifact_ids"] = ["art_long_key_fixture"]
    parent_indices = [sorted(value).index("rows"), *([0] if nested is True else [])] if nested else []
    key_index = sorted(fields).index(key)
    indices = [*parent_indices, key_index]
    async with _executed(value) as executed:
        envelope = json.loads(executed.fitted())
        assert executed.output == value
        manifest = (await executed.page(path="rows", offset=0, limit=1)) if nested is True else envelope
        assert any(cut.get("path_indices") == indices for cut in manifest["truncations"])
        # Root enumeration must also continue when even the key name exceeds the page budget.
        page = await executed.page(path_indices=parent_indices, offset=key_index, limit=1)
        assert page["kind"] == "object" and page["returned_keys"] == 1
        assert page["next_offset"] is None
        for selector, expected in [(indices, text), ([*indices, "key"], key)]:
            recovered = ""
            cursor = 0
            while cursor is not None:
                page = await executed.page(path_indices=selector, start_char=cursor)
                recovered += page["text"]
                following = page["next_start_char"]
                assert following is None or following > cursor
                cursor = following
            assert recovered == expected


@pytest.mark.asyncio
async def test_refitted_partial_object_does_not_retarget_ordinal_paths():
    key = "z" * 1025
    text = "original" * 37_500
    # This earlier-sorting key is absent from the stored preview. Re-indexing
    # that preview would incorrectly identify the visible text as entry zero.
    value = {"a" * 200_000: {}, key: text}
    async with _executed(value) as executed:
        envelope = json.loads(executed.fitted())
        assert {"path_indices": [], "kind": "value"} in envelope["truncations"]
        page = await executed.page(path_indices=[], offset=1, limit=1)
        assert page["truncations"] == [{"path_indices": [1], "kind": "value"}]
        recovered = ""
        cursor = 0
        while cursor is not None:
            page = await executed.page(path_indices=[1], start_char=cursor)
            recovered += page["text"]
            cursor = page["next_start_char"]
        assert recovered == text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "selectors,message",
    [
        ({"path": "", "path_indices": []}, "Pass either path or path_indices, not both"),
        ({"path_indices": [1]}, "path_indices entry 0 does not select a stored collection entry"),
        ({"path_indices": [0, "key", 0]}, "'key' must be the final selector immediately after an object entry"),
        ({"path_indices": [0, 0, "key"]}, "'key' must be the final selector immediately after an object entry"),
    ],
)
async def test_index_paths_reject_conflicts_missing_entries_and_invalid_key_targets(selectors, message):
    async with _executed({"rows": ["first"]}) as executed:
        events = [
            event
            async for event in get_cached_result.get().run(
                {"cache_id": executed.call_id, **selectors}, runtime=executed.runtime
            )
        ]
        [error] = [event.content for event in events if event.type == EventType.ERROR]
        assert error["error_type"] == "CachedResultPathInvalid"
        assert error["error_message"] == message


async def _search_all(executed: _Executed, query: str, **address: Any) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    cursor: int | None = 0
    while cursor is not None:
        page = await executed.page(query=query, offset=cursor, **address)
        assert page["returned_matches"] > 0
        hits.extend(page["matches"])
        following = page["next_offset"]
        assert following is None or following > cursor
        cursor = following
    return hits


@pytest.mark.asyncio
async def test_list_search_locates_a_match_behind_a_huge_key_and_stays_within_budget():
    key = "k" * 20_000
    first = {key: "the needle", "id": "first", "body": "x" * 20_000}
    records = [first] + [{"id": f"rec_{index}", "note": f"needle {index}", "body": "y" * 300} for index in range(60)]
    async with _executed({"records": records}) as executed:
        hits = await _search_all(executed, "needle", path="records")
        behind_key = await executed.page(path_indices=hits[0]["matched_values"][0]["path_indices"])

    assert [hit["index"] for hit in hits] == list(range(61))
    assert hits[0]["matched_values"] == [{"path_indices": [0, 0, sorted(first).index(key)]}]
    assert hits[0]["preview_truncated"] is True
    assert hits[0]["preview"]["id"] == "first"
    assert hits[1]["matched_values"] == [{"path": "records[1].note"}]
    assert behind_key["text"] == "the needle"


@pytest.mark.asyncio
async def test_list_search_bounds_many_long_matched_value_locators():
    record = {f"{'a' * 200}{index}": "needle" for index in range(8)}
    async with _executed({"records": [record]}) as executed:
        [hit] = await _search_all(executed, "needle", path="records")

    assert 1 <= len(hit["matched_values"]) < 8
    assert len(dumps_tool_message(hit["matched_values"])) <= SEARCH_MATCHED_VALUES_CHARS
    assert hit["matched_values_omitted"] == 8 - len(hit["matched_values"])
    assert hit["matched_values"][0] == {"path": f"records[0].{sorted(record)[0]}"}


@pytest.mark.asyncio
async def test_search_reaches_values_addressed_only_by_path_indices_and_the_root_path():
    key = "z" * 1_025
    text = "\n".join(f"line {index}: " + ("needle " if index == 900 else "") + "x" * 40 for index in range(2_000))
    async with _executed({key: text}) as executed:
        envelope = json.loads(executed.fitted())
        [cut] = [entry for entry in envelope["truncations"] if "path_indices" in entry]
        by_indices = await executed.page(path_indices=cut["path_indices"], query="NEEDLE")
    async with _executed(text) as executed:
        at_root = await executed.page(path="", query="needle")
        jump = await executed.page(path="", start_char=at_root["matches"][0]["start_char"])

    assert by_indices["path_indices"] == [0]
    assert [hit["line"] for hit in by_indices["matches"]] == [901]
    assert at_root["path"] == ""
    assert [hit["line"] for hit in at_root["matches"]] == [901]
    assert jump["text"].startswith("needle ")


@pytest.mark.asyncio
async def test_text_search_page_counts_an_escaped_path_and_a_long_source_id():
    key = "\\" * 500
    text = "\n".join(f'line {index}: "needle" \\ ' + "\t" * 60 for index in range(400))
    async with _executed({key: text}, call_id="c" * 200) as executed:
        envelope = json.loads(executed.fitted())
        [cut] = envelope["truncations"]
        address = {"path_indices": cut["path_indices"]} if "path_indices" in cut else {"path": cut["path"]}
        hits: list[dict[str, Any]] = []
        cursor: int | None = 0
        while cursor is not None:
            page = await executed.page(query="NEEDLE", start_char=cursor, **address)
            assert page["returned_matches"] > 0
            hits.extend(page["matches"])
            cursor = page["next_start_char"]

    assert [hit["line"] for hit in hits] == list(range(1, 401))
    assert all(text[hit["start_char"] : hit["start_char"] + 6] == "needle" for hit in hits)


@pytest.mark.asyncio
async def test_large_result_under_a_small_window_is_counted_as_the_model_receives_it():
    """History compaction must measure the fitted message, not the stored result it may never send."""
    value = {"document": "x" * 600_000, "status": "ok"}
    async with _executed(value, execution_model=MODEL) as executed:
        memory = ConversationMemoryManager()
        counted = await memory.count_history_tokens(
            await memory.fit_tool_messages_to_model([executed.live], model=MODEL), model=MODEL
        )
        assert 0 < counted <= BUDGET
        [sent] = fit_tool_messages_to_model([executed.live], model=MODEL)
        expected = await memory.count_history_tokens([sent], model=MODEL)
        recovered = await _page_text(executed, "document")

    assert executed.output == value
    assert counted == expected
    assert recovered == value["document"]
