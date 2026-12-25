"""Integration tests for ``get_cached_result``.

Exercises all three resolution paths against real PostgreSQL:

1. ``cr_*`` IDs round-trip through the ``ResultCache`` table.
2. ``art_*`` IDs round-trip through the artifact store.
3. Any other value is treated as a ``tool_call_id`` and resolved
   from ``conversation_parts.tool_response.output_data``.

Multi-tenant scoping (call_ids and artifact IDs from one conversation
must not resolve in another) and miss behavior (``ToolError`` rather
than silent fallback) are verified.
"""

import asyncio
import csv
from dataclasses import replace
import io
import json
import os
import re
import uuid

from openpyxl import load_workbook
import pytest
import pytest_asyncio

from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.context.tool_context import (
    clear_context,
    get_tenant_id,
    get_user_id,
    service_principal_context,
    set_tenant_context,
)
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations import history_rebuilder
from agentflow_core.database.base import ConversationPartData
from agentflow_core.database.connection import get_database, validate_tenant_name
from agentflow_core.exceptions import ToolError
from agentflow_core.execution_contract import TRUNCATED_TOOL_RESULT_TYPE, build_execution_part_id
from agentflow_core.first_party.builtins.cached_result import get_cached_result
from agentflow_core.model_requests.message_seq import strip_seq_keys
from agentflow_core.observability.usage_context import get_agent_id
from agentflow_core.tool_results.result_bounding import (
    STORED_RESULT_MAX_CHARS,
    count_tool_message_tokens,
    dumps_tool_message,
    fit_tool_messages_to_model,
    tool_result_budget_tokens,
)
from agentflow_core.tools.result_cache import get_result_cache
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.utils.async_tasks import drain_background_tasks
from agentflow_core.utils.datetime_utils import utc_now_aware
from tests.fixtures.conversation_history import insert_historical_conversation_parts
from tests.fixtures.root_turn import running_root_turn

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.usefixtures("owned_agent_runtime"),
]


def _env_tenant() -> str:
    return validate_tenant_name(os.environ["TENANT"])


def _encode_payload(payload: dict) -> tuple[str, int]:
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
    return encoded, len(encoded.encode("utf-8"))


def _runtime(conversation_id: str, *, budget_tokens: int = 50_000):
    return build_tool_runtime_context(
        call_id=f"call_hydrate_{uuid.uuid4().hex}",
        conversation_id=conversation_id,
        parent_call_id="root_1",
        root_call_id="root_1",
        user_id=get_user_id(),
        agent_id=get_agent_id(),
        tenant_id=get_tenant_id(),
        result_model="anthropic/claude-sonnet-4-5",
        result_budget_tokens=budget_tokens,
    )


def _page_tokens(page):
    return count_tool_message_tokens(
        {
            "role": "tool",
            "name": "get_cached_result",
            "tool_call_id": "call_hydrate",
            "content": dumps_tool_message(page),
        },
        model="anthropic/claude-sonnet-4-5",
    )


async def _conversation(**kwargs):
    return await ConversationService.create_conversation(owner_user_id=get_user_id(), agent_id=get_agent_id(), **kwargs)


@pytest_asyncio.fixture
async def report_catalog(owned_agent_runtime):
    await bootstrap_tenant(await get_database())


@pytest.mark.asyncio
async def test_cr_prefix_round_trips_cached_result(monkeypatch, disposable_processing_tenant):
    """Issued references survive cache expiry; all readers preserve source authority and completeness."""
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy import func, insert, select, update

    from agentflow_core.app.endpoints import conversations
    from agentflow_core.artifacts.child_drafts import ARTIFACT_PRIVATE_RESULT_METADATA_KEY
    from agentflow_core.artifacts.result_preview import bounded_tool_result_to_jsonable, is_private_artifact_read_result
    from agentflow_core.bundled.tools.attachments.save_as_file import _build_from_cache
    from agentflow_core.database.connection import get_async_session, tenant_context
    from agentflow_core.database.migration_models import ConversationPart
    from agentflow_core.execution_contract import CACHED_TOOL_RESULT_KEY
    from agentflow_core.first_party.builtins import cached_result as cached_result_module
    from agentflow_core.result_cache.sources import CACHED_RESULTS_TABLE
    from agentflow_core.tools import result_summarizers
    from tests.fixtures.principals import authenticated_principal_fixture

    owner = get_user_id()
    conv = await _conversation(title="durable cr readers")
    other_conv = await _conversation(title="another conversation")
    conversation_id = conv.id
    call_id = f"call_cached_{uuid.uuid4().hex}"
    request_id = f"request_{uuid.uuid4().hex}"
    response_id = f"response_{uuid.uuid4().hex}"
    tool_name = "fixture_cached_query"
    config = result_summarizers._CacheConfig(lambda value: {"total": value["total"]}, "records")
    monkeypatch.setitem(result_summarizers._REGISTRY, tool_name, config)
    runtime = _runtime(conversation_id, budget_tokens=4_000)
    legacy = {"records": [{"index": 0, "company": "Acme"}], "fields": ["index", "company"], "total": 1}
    cache = get_result_cache()
    encoded, size = _encode_payload(legacy)
    cache_id_ref = await cache.store_ref(
        conversation_id,
        encoded,
        tool_name=tool_name,
        tool_call_id=call_id,
        ttl_seconds=300,
    )
    cache_id = cache_id_ref.cache_id if cache_id_ref is not None else None
    assert cache_id is not None
    await insert_historical_conversation_parts(
        ConversationPartData(
            id=request_id,
            conversation_id=conversation_id,
            part_type="tool_request",
            seq=1,
            call_id=call_id,
            parent_call_id="root_1",
            root_call_id="root_1",
            tool_name=tool_name,
            input_data={},
            status="running",
            started_at=utc_now_aware(),
        )
    )
    app = FastAPI()
    app.include_router(conversations.router)

    async def principal():
        return authenticated_principal_fixture(user_id=owner, tenant_name=get_tenant_id(), email="result@example.test")

    app.dependency_overrides[conversations.get_current_principal] = principal
    # Longer than a stored tool message may be, so every reader has to go back to the complete value.
    payload = {
        "records": [
            {"index": i, "company": f"O'Brien & Søn №{i}", "amount": i * 1000, "missing": None, "note": "n" * 150}
            for i in range(1_700)
        ],
        "fields": ["index", "company", "amount", "missing", "note"],
        "total": 1_700,
    }
    assert len(json.dumps(payload["records"])) > STORED_RESULT_MAX_CHARS
    handle = {
        "cache_id": cache_id,
        "tool_name": tool_name,
        "cached_at": "2000-01-01T00:00:00+00:00",
        "expires_at": "2000-01-02T00:00:00+00:00",
    }

    async def stored_state(part_id, changes):
        # These are historical reader fixtures, not writes by an admitted live producer.
        async with get_async_session() as session, session.begin():
            await session.execute(
                update(ConversationPart)
                .where(ConversationPart.id == part_id, ConversationPart.conversation_id == conversation_id)
                .values(**changes)
            )

    try:
        # The real active request owns the live, pre-outbox value.
        assert await get_cached_result(cache_id, runtime=runtime) == legacy
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as pending_client:
            pending_url = f"/conversations/{conversation_id}/cached-results/{cache_id}"
            assert (await pending_client.get(pending_url)).status_code == 404
            assert (await pending_client.get(pending_url + "/items")).status_code == 404
        with monkeypatch.context() as pending:
            pending.setattr(cached_result_module, "OUTBOX_READY_WAIT_SECONDS", 0)
            with pytest.raises(ToolError) as pending_export:
                await _build_from_cache(cache_id, conversation_id, "csv", runtime=runtime)
            assert pending_export.value.error_type == "ToolResultNotReady"
            assert pending_export.value.is_retryable is True
            assert pending_export.value.tool_name == "save_as_file"
        await insert_historical_conversation_parts(
            ConversationPartData(
                id=response_id,
                conversation_id=conversation_id,
                part_type="tool_response",
                seq=2,
                call_id=call_id,
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name=tool_name,
                output_data=legacy,
                status="completed",
                started_at=utc_now_aware(),
            )
        )
        await stored_state(request_id, {"status": "completed"})
        # Previously issued live references without saved handle metadata remain readable.
        assert await get_cached_result(cache_id, runtime=runtime) == legacy
        await stored_state(response_id, {"output_data": payload, "extra_metadata": {CACHED_TOOL_RESULT_KEY: handle}})
        await cache.clear_conversation(conversation_id)
        async with get_async_session() as session:
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(CACHED_RESULTS_TABLE)
                    .where(CACHED_RESULTS_TABLE.c.conversation_id == conversation_id)
                )
                == 0
            )
        rows = []
        offset = 0
        pages = 0
        wide_runtime = _runtime(conversation_id, budget_tokens=20_000)
        while offset is not None:
            page = await get_cached_result(cache_id, path="records", offset=offset, runtime=wide_runtime)
            rows.extend(page["items"])
            offset = page["next_offset"]
            pages += 1
        assert pages > 1 and rows == payload["records"]
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            url = f"/conversations/{conversation_id}/cached-results/{cache_id}"
            full = await client.get(url)
            assert full.status_code == 200 and full.json()["data"] == payload
            items = await client.get(url + "/items")
            assert items.status_code == 200 and items.json()["items"] == payload["records"]
            assert (await client.get(f"/conversations/{other_conv.id}/cached-results/{cache_id}")).status_code == 404
            with pytest.raises(ToolError) as wrong_conversation:
                await get_cached_result(cache_id, runtime=_runtime(other_conv.id))
            assert wrong_conversation.value.error_type == "CachedResultNotFound"
            sibling = replace(runtime, execution=replace(runtime.execution, parent_call_id="sibling"))
            with pytest.raises(ToolError) as wrong_owner:
                await get_cached_result(cache_id, runtime=sibling)
            assert wrong_owner.value.error_type == "CachedResultNotFound"
            with pytest.raises(ToolError):
                await _build_from_cache(cache_id, conversation_id, "csv", runtime=sibling)
            with service_principal_context(disposable_processing_tenant):
                async with tenant_context(disposable_processing_tenant):
                    with pytest.raises(ToolError) as wrong_tenant:
                        await get_cached_result(cache_id, runtime=_runtime(conversation_id))
                    assert wrong_tenant.value.error_type == "CachedResultNotFound"
                    assert (await client.get(url)).status_code == 404
            csv_bytes, _, _ = await _build_from_cache(cache_id, conversation_id, "csv", runtime=runtime)
            csv_rows = list(csv.reader(io.StringIO(csv_bytes.decode("utf-8"))))
            assert csv_rows[0] == payload["fields"] and len(csv_rows) == 1_701
            assert csv_rows[1][:4] == ["0", "O'Brien & Søn №0", "0", ""]
            assert csv_rows[-1][:4] == ["1699", "O'Brien & Søn №1699", "1699000", ""]
            xlsx_bytes, _, _ = await _build_from_cache(cache_id, conversation_id, "xlsx", runtime=runtime)
            book = load_workbook(io.BytesIO(xlsx_bytes))
            sheet = book.active
            assert sheet is not None and sheet.max_row == 1_701
            assert [cell.value for cell in sheet[2]][:4] == [0, "O'Brien & Søn №0", 0, None]
            assert [cell.value for cell in sheet[1_701]][:4] == [1699, "O'Brien & Søn №1699", 1699000, None]
            book.close()
            monkeypatch.delitem(result_summarizers._REGISTRY, tool_name)
            assert (await client.get(url + "/items")).status_code == 404
            assert (await client.get(url)).json()["data"] == payload
            monkeypatch.setitem(result_summarizers._REGISTRY, tool_name, config)
            truncated = bounded_tool_result_to_jsonable(payload, retain_full_result=False)
            assert truncated["truncated"] is True
            await stored_state(response_id, {"output_data": truncated})
            with pytest.raises(ToolError, match="stored truncated"):
                await get_cached_result(cache_id, runtime=runtime)
            with pytest.raises(ToolError, match="stored truncated"):
                await _build_from_cache(cache_id, conversation_id, "xlsx", runtime=runtime)
            assert (await client.get(url)).status_code == 404
            assert (await client.get(url + "/items")).status_code == 404
            await stored_state(
                response_id,
                {
                    "output_data": payload,
                    "extra_metadata": {CACHED_TOOL_RESULT_KEY: handle, ARTIFACT_PRIVATE_RESULT_METADATA_KEY: True},
                },
            )
            assert is_private_artifact_read_result(await get_cached_result(cache_id, path="records", runtime=runtime))
            assert (await client.get(url)).status_code == 404
            assert (await client.get(url + "/items")).status_code == 404
            with pytest.raises(ToolError, match="private artifact results cannot be exported"):
                await _build_from_cache(cache_id, conversation_id, "csv", runtime=runtime)
            await stored_state(response_id, {"extra_metadata": {CACHED_TOOL_RESULT_KEY: handle}})
            async with get_async_session() as session:
                assert (
                    await session.scalar(
                        select(func.count())
                        .select_from(CACHED_RESULTS_TABLE)
                        .where(CACHED_RESULTS_TABLE.c.conversation_id == conversation_id)
                    )
                    == 0
                )
                await session.execute(
                    insert(CACHED_RESULTS_TABLE).values(
                        id=cache_id,
                        conversation_id=conversation_id,
                        data=legacy,
                        items_key="records",
                        tool_name=tool_name,
                        tool_call_id=call_id,
                    )
                )
                await session.commit()
            duplicate_id = f"duplicate_{uuid.uuid4().hex}"
            await insert_historical_conversation_parts(
                ConversationPartData(
                    id=duplicate_id,
                    conversation_id=conversation_id,
                    part_type="tool_response",
                    seq=3,
                    call_id="ambiguous_source",
                    parent_call_id="sibling",
                    root_call_id="root_1",
                    tool_name=tool_name,
                    output_data=legacy,
                    status="completed",
                    started_at=utc_now_aware(),
                    extra_metadata={CACHED_TOOL_RESULT_KEY: handle},
                )
            )
            with pytest.raises(ToolError, match="unique active source"):
                await get_cached_result(cache_id, runtime=runtime)
            assert (await client.get(url)).status_code == 404
            await stored_state(duplicate_id, {"replaced_at": utc_now_aware()})
            assert (await client.get(url)).json()["data"] == payload
            await stored_state(response_id, {"replaced_at": utc_now_aware()})
            assert await cache.get_source(conversation_id, cache_id) is not None
            with pytest.raises(ToolError, match="unique active source"):
                await get_cached_result(cache_id, runtime=runtime)
            with pytest.raises(ToolError, match="unique active source"):
                await _build_from_cache(cache_id, conversation_id, "csv", runtime=runtime)
            assert (await client.get(url)).status_code == 404
            assert (await client.get(url + "/items")).status_code == 404
    finally:
        await cache.clear_conversation(conversation_id)
        await ConversationService.delete_conversation(other_conv.id)
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", ["export", "dataset"])
async def test_a_reader_waiting_for_the_outbox_returns_when_it_commits(monkeypatch, reader):
    """Fails when an outbox write leaves these readers to sit out their whole wait for it (ES-1191)."""
    from agentflow_core import dataset_store
    from agentflow_core.execution.recording import ExecutionService
    from agentflow_core.execution_contract import HANDLER_COMPLETE_EXECUTION_PART
    from agentflow_core.first_party.builtins import cached_result as cached_result_module
    from agentflow_core.outbox_service import drain_outbox, enqueue_outbox

    module = cached_result_module if reader == "export" else dataset_store
    waiting = asyncio.Event()
    wait_for_change = module.wait_for_conversation_stream_change

    async def announce_wait(cursor, **kwargs):
        waiting.set()
        return await wait_for_change(cursor, **kwargs)

    monkeypatch.setattr(module, "wait_for_conversation_stream_change", announce_wait)
    # Far past the deadline below, so only a wake can end the wait in time.
    monkeypatch.setattr(module, "OUTBOX_READY_WAIT_SECONDS", 60)
    async with running_root_turn(get_user_id(), agent_id=get_agent_id()) as writer:
        conversation_id = writer.conversation_id
        call_id, output = f"call_{uuid.uuid4().hex}", {"records": [{"id": 1}]}
        request = await ExecutionService.start_execution_part(
            call_id=call_id,
            conversation_id=conversation_id,
            tool_name="list_records",
            part_type="tool_request",
            input_data={},
            parent_call_id=writer.call_id,
            root_call_id=writer.call_id,
            seq=1,
        )
        cached = await get_result_cache().store_ref(
            conversation_id, _encode_payload(output)[0], tool_name="list_records", tool_call_id=call_id, ttl_seconds=300
        )
        assert cached is not None
        owner = _runtime(conversation_id)
        owner = replace(
            owner, execution=replace(owner.execution, parent_call_id=writer.call_id, root_call_id=writer.call_id)
        )
        if reader == "export":
            read = cached_result_module.cached_tool_result_for_export(cached.cache_id, runtime=owner)
        else:
            read = dataset_store.resolve_public_cached_sources(conversation_id, [cached.cache_id])
        await enqueue_outbox(
            HANDLER_COMPLETE_EXECUTION_PART,
            {"part_id": request.id, "output_data": output, "status": "completed"},
            apply_inline=False,
        )
        async with asyncio.timeout(15):
            pending = asyncio.create_task(read)
            started = asyncio.create_task(waiting.wait())
            await asyncio.wait({pending, started}, return_when=asyncio.FIRST_COMPLETED)
            assert started.done(), "the read ended before it waited"
            while await drain_outbox() > 0:
                pass
            result = await pending
        assert (result if reader == "export" else result[cached.cache_id].value) == output


@pytest.mark.asyncio
async def test_cr_cache_id_does_not_resolve_under_other_tenant(disposable_processing_tenant):
    """An independently bound tenant cannot read or clear another tenant's cached conversation result."""
    from agentflow_core.database.connection import tenant_context

    tenant_a = _env_tenant()
    tenant_b = disposable_processing_tenant
    payload = {"items": [{"id": 1, "secret": "tenant-a-only"}], "total": 1}

    set_tenant_context(tenant_a)
    conv = await _conversation(title="cr xtenant")
    conversation_id = conv.id
    cache = get_result_cache()
    encoded, encoded_byte_length = _encode_payload(payload)
    cache_id_ref = await cache.store_ref(
        conversation_id,
        encoded,
        tool_name="list_records",
        tool_call_id="call_list",
        ttl_seconds=300,
    )
    cache_id = cache_id_ref.cache_id if cache_id_ref is not None else None
    assert cache_id is not None

    try:
        # Same tenant resolves it.
        assert await cache.get(conversation_id, cache_id) == payload

        # A different tenant, same conversation_id + cache_id: must miss on
        # every read path, and the resolver tool must raise rather than serve.
        with service_principal_context(tenant_b):
            async with tenant_context(tenant_b):
                assert await cache.get(conversation_id, cache_id) is None
                assert await cache.get_items(conversation_id, cache_id) is None
                with pytest.raises(ToolError, match=cache_id):
                    await get_cached_result(cache_id, runtime=_runtime(conversation_id))

                # Tenant B clearing the conversation must not delete tenant A's row.
                await cache.clear_conversation(conversation_id)
        assert await cache.get(conversation_id, cache_id) == payload
    finally:
        set_tenant_context(tenant_a)
        await get_result_cache().clear_conversation(conversation_id)
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
async def test_store_without_tenant_context_skips_cache():
    """No tenant bound → store skips (returns None) instead of writing an
    unscoped, cross-tenant-resolvable row."""
    clear_context()
    conv_id = f"conv_no_tenant_{uuid.uuid4().hex[:8]}"
    try:
        payload = {"items": [1]}
        encoded, encoded_byte_length = _encode_payload(payload)
        cache_id_ref = await get_result_cache().store_ref(
            conv_id,
            encoded,
            tool_name="list_records",
            tool_call_id="call_list",
            ttl_seconds=300,
        )
        cache_id = cache_id_ref.cache_id if cache_id_ref is not None else None
        assert cache_id is None
    finally:
        set_tenant_context(_env_tenant())


@pytest.mark.asyncio
async def test_principal_tenant_binding_resolves_cached_result():
    """Principal resolution alone (no ``set_request_tool_context``) must make
    cached-result reads resolve.

    Reproduces the conversations cached-result GET path: those handlers only
    resolve a principal via the auth dependency and never call
    ``set_request_tool_context``. ``_apply_tenant_context`` (the single tenant
    binding point every authenticated principal passes through) must therefore
    bind the tool-context tenant so ``ResultCache.get`` resolves instead of
    failing closed → 404 for every tenant.
    """
    from agentflow_core.app.middleware.auth import tenant as auth_tenant

    tenant = _env_tenant()
    payload = {"items": [{"id": 1, "name": "alice"}], "total": 1}

    set_tenant_context(tenant)
    conv = await _conversation(title="principal bind")
    conversation_id = conv.id
    encoded, encoded_byte_length = _encode_payload(payload)
    cache_id_ref = await get_result_cache().store_ref(
        conversation_id,
        encoded,
        tool_name="list_records",
        tool_call_id="call_list",
        items_key="items",
        ttl_seconds=300,
    )
    cache_id = cache_id_ref.cache_id if cache_id_ref is not None else None
    assert cache_id is not None

    try:
        # Drop all request context, then bind ONLY via the real middleware
        # helper — exactly what a cached-result GET request does (principal
        # resolution, no per-endpoint tool-context setup).
        clear_context()
        assert await get_result_cache().get(conversation_id, cache_id) is None

        auth_tenant._apply_tenant_context(
            tenant,
            invalid_detail="irrelevant",
        )
        assert await get_result_cache().get(conversation_id, cache_id) == payload
        assert await get_result_cache().get_items(conversation_id, cache_id) == payload["items"]
    finally:
        set_tenant_context(tenant)
        await get_result_cache().clear_conversation(conversation_id)
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
async def test_art_prefix_round_trips_artifact(report_catalog):
    base_ts = utc_now_aware()
    artifact_content = {"title": "Quarterly update", "content": "All systems are operating normally."}
    conv = await _conversation(
        title="art round trip",
    )
    conversation_id = conv.id

    try:
        await insert_historical_conversation_parts(
            ConversationPartData(
                id="p_a1",
                conversation_id=conversation_id,
                part_type="agent_text",
                seq=1,
                call_id="root_1",
                content="drafting report",
                started_at=base_ts,
            )
        )
        artifact = await ArtifactService.create_artifact(
            conversation_id=conversation_id,
            artifact_type="report",
            content=artifact_content,
            created_by_part_id="p_a1",
        )

        result = await get_cached_result(artifact.id, runtime=_runtime(conversation_id))

        assert result == artifact.content
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
async def test_call_id_resolves_to_tool_response_output_data():
    base_ts = utc_now_aware()
    output_data = {"hits": [{"text": "first chunk"}, {"text": "second chunk"}]}
    call_id = f"call_search_web_{uuid.uuid4().hex[:8]}"
    conv = await _conversation(
        title="call_id round trip",
    )
    conversation_id = conv.id

    try:
        await insert_historical_conversation_parts(
            ConversationPartData(
                id="p_u1",
                conversation_id=conversation_id,
                part_type="user",
                seq=1,
                content="search please",
                started_at=base_ts,
            )
        )
        await insert_historical_conversation_parts(
            ConversationPartData(
                id="p_tr1",
                conversation_id=conversation_id,
                part_type="tool_request",
                seq=2,
                call_id=call_id,
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name="search_web",
                input_data={"query": "anything"},
                status="running",
                started_at=base_ts,
            )
        )
        await insert_historical_conversation_parts(
            ConversationPartData(
                id="p_tr1_resp",
                conversation_id=conversation_id,
                part_type="tool_response",
                seq=3,
                call_id=call_id,
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name="search_web",
                output_data=output_data,
                status="completed",
                started_at=base_ts,
            )
        )

        result = await get_cached_result(call_id, runtime=_runtime(conversation_id))

        assert result == output_data
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
async def test_oversized_value_pages_back_completely_for_every_source_class(report_catalog):
    long_text = "".join(f"line {index}: " + "x" * 40 + "\n" for index in range(400))
    rows = [{"id": f"row_{index}", "note": "y" * 60} for index in range(150)]
    fields = {str(uuid.UUID(int=index + 1)): index for index in range(200)}
    short_items = [10] * 1_700
    payload = {**fields, "content": long_text, "rows": rows, "short_items": short_items, "status": "ok"}
    budget_tokens = 2_000
    base_ts = utc_now_aware()
    suffix = uuid.uuid4().hex[:8]
    call_id = f"call_oversized_{suffix}"
    conv = await _conversation(title="oversized paging")
    conversation_id = conv.id
    cache = get_result_cache()

    try:
        encoded, encoded_byte_length = _encode_payload(payload)
        cache_id_ref = await cache.store_ref(
            conversation_id,
            encoded,
            tool_name="large_operation",
            tool_call_id=call_id,
            ttl_seconds=300,
        )
        cache_id = cache_id_ref.cache_id if cache_id_ref is not None else None
        assert cache_id is not None

        await insert_historical_conversation_parts(
            ConversationPartData(
                id=f"p_a_{suffix}",
                conversation_id=conversation_id,
                part_type="agent_text",
                seq=1,
                call_id="root_1",
                content="created artifact",
                started_at=base_ts,
            )
        )
        artifact = await ArtifactService.create_artifact(
            conversation_id=conversation_id,
            artifact_type="report",
            content=payload,
            created_by_part_id=f"p_a_{suffix}",
        )
        persisted_artifact_content = artifact.content
        await insert_historical_conversation_parts(
            ConversationPartData(
                id=f"p_call_{suffix}",
                conversation_id=conversation_id,
                part_type="tool_response",
                seq=2,
                call_id=call_id,
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name="large_operation",
                output_data=payload,
                status="completed",
                started_at=base_ts,
            )
        )

        for source_id in (cache_id, artifact.id, call_id):
            source_payload = persisted_artifact_content if source_id == artifact.id else payload
            runtime = _runtime(conversation_id, budget_tokens=budget_tokens)
            first = await get_cached_result(source_id, runtime=runtime)
            object_pages = [first]
            while object_pages[-1]["next_offset"] is not None:
                object_pages.append(
                    await get_cached_result(source_id, offset=object_pages[-1]["next_offset"], runtime=runtime)
                )
            keys = [key for page in object_pages for key in page["value"]]
            assert keys == sorted(source_payload)
            recovered_fields = {key: value for page in object_pages for key, value in page["value"].items()}
            assert {key: recovered_fields[key] for key in fields} == fields
            assert recovered_fields["status"] == "ok"
            assert all(page["kind"] == "object" and page["total_keys"] == len(source_payload) for page in object_pages)
            assert all(_page_tokens(page) <= budget_tokens for page in object_pages)

            short_pages = [await get_cached_result(source_id, path="short_items", runtime=runtime)]
            while short_pages[-1]["next_offset"] is not None:
                short_pages.append(
                    await get_cached_result(
                        source_id, path="short_items", offset=short_pages[-1]["next_offset"], runtime=runtime
                    )
                )
            assert [item for page in short_pages for item in page["items"]] == short_items
            assert all(_page_tokens(page) <= budget_tokens for page in short_pages)

            text_pages = [await get_cached_result(source_id, path="content", runtime=runtime)]
            while text_pages[-1]["next_start_char"] is not None:
                text_pages.append(
                    await get_cached_result(
                        source_id, path="content", start_char=text_pages[-1]["next_start_char"], runtime=runtime
                    )
                )
            assert "".join(page["text"] for page in text_pages) == long_text
            assert all(_page_tokens(page) <= budget_tokens for page in text_pages)

            row_pages = [await get_cached_result(source_id, path="rows", runtime=runtime)]
            while row_pages[-1]["next_offset"] is not None:
                row_pages.append(
                    await get_cached_result(
                        source_id, path="rows", offset=row_pages[-1]["next_offset"], runtime=runtime
                    )
                )
            assert [row for page in row_pages for row in page["items"]] == rows
            assert all(_page_tokens(page) <= budget_tokens for page in row_pages)

            assert all(len(pages) >= 3 for pages in (object_pages, short_pages, text_pages, row_pages))

            limited = await get_cached_result(source_id, path="rows", offset=10, limit=3, runtime=runtime)
            assert limited["items"] == rows[10:13]
            assert limited["next_offset"] == 13

            with pytest.raises(ToolError) as exc_info:
                await get_cached_result(source_id, path="rows", start_char=0, runtime=runtime)
            assert exc_info.value.error_type == "CachedResultPathInvalid"

        assert await cache.get(conversation_id, cache_id) == payload
        persisted_artifact = await ArtifactService.get_artifact(artifact.id)
        assert persisted_artifact is not None
        assert persisted_artifact.content == persisted_artifact_content
        persisted_call = await ConversationService.get_execution_response_by_call_id(conversation_id, call_id)
        assert persisted_call is not None
        assert persisted_call.output_data == payload
    finally:
        await cache.clear_conversation(conversation_id)
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
async def test_query_finds_every_text_offset_and_list_item_for_every_source_class(report_catalog):
    lines = [f"line {index}: " + ("NeedLe here " if index % 3 == 0 else "") + "x" * 30 for index in range(300)]
    long_text = "\n".join(lines)
    expected_offsets = [match.start() for match in re.finditer("needle", long_text, re.IGNORECASE)]
    rows = [
        {"id": f"row_{index}", "note": f"needle {index}" if index % 7 == 0 else "hay", "body": "y" * 600}
        for index in range(150)
    ]
    rows[4]["tags"] = ["blue", "NEEDLE"]
    expected_indices = sorted([index for index in range(150) if index % 7 == 0] + [4])
    payload = {"content": long_text, "rows": rows, "status": "ok"}
    budget_tokens = 2_000
    base_ts = utc_now_aware()
    suffix = uuid.uuid4().hex[:8]
    call_id = f"call_search_{suffix}"
    conv = await _conversation(title="search stored result")
    conversation_id = conv.id
    cache = get_result_cache()

    try:
        encoded, encoded_byte_length = _encode_payload(payload)
        cache_id_ref = await cache.store_ref(
            conversation_id,
            encoded,
            tool_name="large_operation",
            tool_call_id=call_id,
            ttl_seconds=300,
        )
        cache_id = cache_id_ref.cache_id if cache_id_ref is not None else None
        assert cache_id is not None

        await insert_historical_conversation_parts(
            ConversationPartData(
                id=f"p_a_{suffix}",
                conversation_id=conversation_id,
                part_type="agent_text",
                seq=1,
                call_id="root_1",
                content="created artifact",
                started_at=base_ts,
            )
        )
        artifact = await ArtifactService.create_artifact(
            conversation_id=conversation_id,
            artifact_type="report",
            content=payload,
            created_by_part_id=f"p_a_{suffix}",
        )
        await insert_historical_conversation_parts(
            ConversationPartData(
                id=f"p_call_{suffix}",
                conversation_id=conversation_id,
                part_type="tool_response",
                seq=2,
                call_id=call_id,
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name="large_operation",
                output_data=payload,
                status="completed",
                started_at=base_ts,
            )
        )

        for source_id in (cache_id, artifact.id, call_id):
            runtime = _runtime(conversation_id, budget_tokens=budget_tokens)

            text_pages = [await get_cached_result(source_id, path="content", query="needle", runtime=runtime)]
            while text_pages[-1]["next_start_char"] is not None:
                text_pages.append(
                    await get_cached_result(
                        source_id,
                        path="content",
                        query="needle",
                        start_char=text_pages[-1]["next_start_char"],
                        runtime=runtime,
                    )
                )
            assert len(text_pages) > 1
            assert all(_page_tokens(page) <= budget_tokens for page in text_pages)
            assert {page["total_matches"] for page in text_pages} == {len(expected_offsets)}
            text_hits = [hit for page in text_pages for hit in page["matches"]]
            assert [hit["start_char"] for hit in text_hits] == expected_offsets
            assert [hit["line"] for hit in text_hits] == list(range(1, 301, 3))
            assert all(hit["snippet"] == lines[hit["line"] - 1] for hit in text_hits)
            jump = await get_cached_result(
                source_id, path="content", start_char=text_hits[5]["start_char"], runtime=runtime
            )
            assert jump["text"].startswith("NeedLe here ")

            row_pages = [await get_cached_result(source_id, path="rows", query="needle", runtime=runtime)]
            while row_pages[-1]["next_offset"] is not None:
                row_pages.append(
                    await get_cached_result(
                        source_id, path="rows", query="needle", offset=row_pages[-1]["next_offset"], runtime=runtime
                    )
                )
            assert len(row_pages) > 1
            assert all(_page_tokens(page) <= budget_tokens for page in row_pages)
            assert {page["total_matches"] for page in row_pages} == {len(expected_indices)}
            row_hits = [hit for page in row_pages for hit in page["matches"]]
            assert [hit["index"] for hit in row_hits] == expected_indices
            assert [hit["path"] for hit in row_hits] == [f"rows[{index}]" for index in expected_indices]
            assert row_hits[1]["matched_values"] == [{"path": "rows[4].tags[1]"}]
            assert row_hits[2]["matched_values"] == [{"path": "rows[7].note"}]
            assert row_hits[2]["preview"]["id"] == "row_7"
            assert row_hits[2]["preview_truncated"] is True
            assert len(row_hits[2]["preview"]["body"]) < len(rows[7]["body"])

            limited = await get_cached_result(
                source_id, path="rows", query="needle", offset=5, limit=2, runtime=runtime
            )
            assert [hit["index"] for hit in limited["matches"]] == [7, 14]
            assert limited["next_offset"] == 21

            missing = await get_cached_result(source_id, path="content", query="absent", runtime=runtime)
            assert (missing["total_matches"], missing["matches"], missing["next_start_char"]) == (0, [], None)

            with pytest.raises(ToolError) as exc_info:
                await get_cached_result(source_id, query="needle", runtime=runtime)
            assert exc_info.value.error_type == "CachedResultPathInvalid"
            with pytest.raises(ToolError) as exc_info:
                await get_cached_result(source_id, path="content", query="needle", offset=0, runtime=runtime)
            assert exc_info.value.error_type == "CachedResultPathInvalid"

        assert await cache.get(conversation_id, cache_id) == payload
    finally:
        await cache.clear_conversation(conversation_id)
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
async def test_rebuilt_history_fit_to_a_model_points_back_to_the_complete_persisted_result():
    model = "anthropic/claude-sonnet-4-5"
    budget_tokens = tool_result_budget_tokens(model)
    output_data = {
        "summary": "x" * (budget_tokens // 2),
        "records": [{"id": f"rec_{index}", "body": "z" * 200} for index in range(1_500)],
    }
    base_ts = utc_now_aware()
    suffix = uuid.uuid4().hex[:8]
    call_id = f"call_large_{suffix}"
    conv = await _conversation(title="rebuilt history fit")
    conversation_id = conv.id

    try:
        for part in (
            ConversationPartData(
                id=f"p_u_{suffix}",
                conversation_id=conversation_id,
                part_type="user",
                seq=1,
                content="fetch everything",
                started_at=base_ts,
            ),
            ConversationPartData(
                id=f"p_req_{suffix}",
                conversation_id=conversation_id,
                part_type="tool_request",
                seq=2,
                call_id=call_id,
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name="any_tool",
                input_data={},
                status="running",
                started_at=base_ts,
            ),
            ConversationPartData(
                id=f"p_resp_{suffix}",
                conversation_id=conversation_id,
                part_type="tool_response",
                seq=3,
                call_id=call_id,
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name="any_tool",
                output_data=output_data,
                status="completed",
                started_at=base_ts,
            ),
        ):
            await insert_historical_conversation_parts(part)

        history = strip_seq_keys(await history_rebuilder.rebuild(conversation_id))
        fitted = fit_tool_messages_to_model(history, model=model)
        assert fit_tool_messages_to_model(history, model=model) == fitted

        [tool_message] = [message for message in fitted if message["role"] == "tool"]
        envelope = json.loads(tool_message["content"])
        assert count_tool_message_tokens(tool_message, model=model) <= budget_tokens
        assert envelope["tool_result_truncated"] is True
        assert envelope["tool_name"] == "any_tool"
        assert envelope["retrieval"]["cache_id"] == call_id
        [records_cut] = envelope["truncations"]
        assert records_cut == {
            "path": "records",
            "kind": "list",
            "shown": len(envelope["preview"]["records"]),
            "total": 1_500,
        }
        assert envelope["preview"]["summary"] == output_data["summary"]
        assert envelope["preview"]["records"] == output_data["records"][: records_cut["shown"]]

        runtime = _runtime(conversation_id, budget_tokens=budget_tokens)
        pages = [
            await get_cached_result(
                envelope["retrieval"]["cache_id"],
                path=records_cut["path"],
                offset=records_cut["shown"],
                runtime=runtime,
            )
        ]
        while pages[-1]["next_offset"] is not None:
            pages.append(
                await get_cached_result(call_id, path="records", offset=pages[-1]["next_offset"], runtime=runtime)
            )
        recovered = envelope["preview"]["records"] + [item for page in pages for item in page["items"]]
        assert recovered == output_data["records"]
    finally:
        await ConversationService.delete_conversation(conversation_id)


# The last history-cache schema versions whose snapshots rendered schema-v1
# truncation envelopes, which carry no ``truncations`` manifest.
_V1_ENVELOPE_ROOT_HISTORY_SCHEMA = 9
_V1_ENVELOPE_SUB_AGENT_HISTORY_SCHEMA = 7


def _v1_envelope_tool_message(*, tool_name: str, call_id: str, seq: int, preview_chars: int) -> dict:
    """A tool message exactly as the pre-manifest release cached it."""
    envelope = {
        "tool_result_type": TRUNCATED_TOOL_RESULT_TYPE,
        "tool_result_schema_version": 1,
        "tool_result_truncated": True,
        "reason": "Tool result exceeded the LLM-history size limit.",
        "tool_name": tool_name,
        "preview": {"records": "v" * preview_chars},
    }
    return {"role": "tool", "name": tool_name, "tool_call_id": call_id, "content": json.dumps(envelope), "_seq": seq}


@pytest.mark.asyncio
async def test_root_history_snapshot_from_the_v1_envelope_release_is_rebuilt_not_served():
    model = "anthropic/claude-sonnet-4-5"
    budget_tokens = tool_result_budget_tokens(model)
    output_data = {"records": [{"id": f"rec_{index}", "body": "z" * 200} for index in range(1_500)]}
    base_ts = utc_now_aware()
    suffix = uuid.uuid4().hex[:8]
    call_id = f"call_v1_{suffix}"
    conv = await _conversation(title="v1 envelope root snapshot")
    conversation_id = conv.id

    try:
        for part in (
            ConversationPartData(
                id=f"p_u_{suffix}",
                conversation_id=conversation_id,
                part_type="user",
                seq=1,
                content="fetch everything",
                started_at=base_ts,
            ),
            ConversationPartData(
                id=f"p_req_{suffix}",
                conversation_id=conversation_id,
                part_type="tool_request",
                seq=2,
                call_id=call_id,
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name="any_tool",
                input_data={},
                status="running",
                started_at=base_ts,
            ),
            ConversationPartData(
                id=f"p_resp_{suffix}",
                conversation_id=conversation_id,
                part_type="tool_response",
                seq=3,
                call_id=call_id,
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name="any_tool",
                output_data=output_data,
                status="completed",
                started_at=base_ts,
            ),
        ):
            await insert_historical_conversation_parts(part)

        fresh = await history_rebuilder.rebuild(conversation_id)
        # The rebuild writes its snapshot in the background; let it land before replacing it.
        await drain_background_tasks()
        cache_key = history_rebuilder._cache_key(conversation_id)
        snapshot = await history_rebuilder._history_cache.get(cache_key)
        assert snapshot is not None
        await history_rebuilder._history_cache.set(
            cache_key,
            {
                **snapshot,
                "schema_version": _V1_ENVELOPE_ROOT_HISTORY_SCHEMA,
                "history": [
                    message
                    if message.get("role") != "tool"
                    else _v1_envelope_tool_message(
                        tool_name="any_tool", call_id=call_id, seq=message["_seq"], preview_chars=budget_tokens * 2
                    )
                    for message in snapshot["history"]
                ],
            },
        )

        replayed = await history_rebuilder.rebuild(conversation_id)

        assert replayed == fresh
        [tool_message] = [
            message
            for message in fit_tool_messages_to_model(strip_seq_keys(replayed), model=model)
            if message["role"] == "tool"
        ]
        envelope = json.loads(tool_message["content"])
        assert envelope["tool_result_schema_version"] == 2
        assert envelope["truncations"][0]["path"] == "records"
    finally:
        await history_rebuilder._history_cache.delete(history_rebuilder._cache_key(conversation_id))
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
async def test_sub_agent_history_snapshot_from_the_v1_envelope_release_is_rebuilt_not_served():
    tool_name = "V1EnvelopeSubAgent"
    call_id = f"sa_v1_{uuid.uuid4().hex[:8]}"
    conv = await _conversation(title="v1 envelope sub-agent snapshot")
    conversation_id = conv.id
    cache_key = None

    try:
        await insert_historical_conversation_parts(
            ConversationPartData(
                id=build_execution_part_id(conversation_id, call_id),
                conversation_id=conversation_id,
                tool_name=tool_name,
                part_type="sub_agent_request",
                input_data={"message": "summarize the records"},
                call_id=call_id,
                parent_call_id="root_1",
                root_call_id="root_1",
                seq=10,
                status="completed",
                started_at=utc_now_aware(),
            ),
            ConversationPartData(
                id=f"dq_{uuid.uuid4().hex[:12]}",
                conversation_id=conversation_id,
                part_type="user",
                parent_call_id=call_id,
                root_call_id="root_1",
                content="summarize the records",
                seq=11,
                started_at=utc_now_aware(),
            ),
            ConversationPartData(
                id=f"seg_{uuid.uuid4().hex[:12]}",
                conversation_id=conversation_id,
                part_type="agent_text",
                call_id=call_id,
                parent_call_id=call_id,
                root_call_id="root_1",
                content="The records are summarized.",
                seq=12,
                status="completed",
                started_at=utc_now_aware(),
            ),
        )

        fresh = await history_rebuilder.get_sub_agent_scoped_history_cached(conversation_id, tool_name, before_seq=100)
        assert [message["role"] for message in fresh] == ["user", "assistant"]
        assert fresh[0]["content"].endswith("summarize the records")
        assert fresh[1]["content"] == "The records are summarized."
        structural_version, _ = await history_rebuilder._get_conversation_snapshot_versions(conversation_id)
        cache_key = history_rebuilder._sub_agent_history_cache_key(conversation_id, tool_name, structural_version)
        snapshot = await history_rebuilder._sub_agent_history_cache.get(cache_key)
        assert snapshot is not None
        await history_rebuilder._sub_agent_history_cache.set(
            cache_key,
            {
                **snapshot,
                "schema_version": _V1_ENVELOPE_SUB_AGENT_HISTORY_SCHEMA,
                "history": [
                    *snapshot["history"],
                    _v1_envelope_tool_message(tool_name="any_tool", call_id="call_child", seq=12, preview_chars=10),
                ],
            },
        )

        replayed = await history_rebuilder.get_sub_agent_scoped_history_cached(
            conversation_id, tool_name, before_seq=100
        )

        assert replayed == fresh
    finally:
        if cache_key is not None:
            await history_rebuilder._sub_agent_history_cache.delete(cache_key)
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
async def test_running_call_id_raises_retryable_not_ready_error():
    base_ts = utc_now_aware()
    suffix = uuid.uuid4().hex[:8]
    call_id = f"call_running_{suffix}"
    conv = await _conversation(title="call_id not ready")
    conversation_id = conv.id

    try:
        await insert_historical_conversation_parts(
            ConversationPartData(
                id=f"p_running_{suffix}",
                conversation_id=conversation_id,
                part_type="tool_request",
                seq=1,
                call_id=call_id,
                parent_call_id="root_1",
                root_call_id="root_1",
                tool_name="retrieval",
                input_data={"query": "anything"},
                status="running",
                started_at=base_ts,
            )
        )

        with pytest.raises(ToolError) as exc_info:
            await get_cached_result(call_id, runtime=_runtime(conversation_id))

        error = exc_info.value
        assert error.error_type == "ToolResultNotReady"
        assert error.is_retryable is True
        assert error.details == {
            "source": "tool_response",
            "tool_call_id": call_id,
        }
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
async def test_call_id_from_other_conversation_raises():
    base_ts = utc_now_aware()
    call_id = f"call_xtenant_{uuid.uuid4().hex[:8]}"

    conv_a = (await _conversation(title="conv a")).id
    conv_b = (await _conversation(title="conv b")).id

    try:
        await insert_historical_conversation_parts(
            ConversationPartData(
                id="p_tr_a_resp",
                conversation_id=conv_a,
                part_type="tool_response",
                seq=1,
                call_id=call_id,
                parent_call_id="root_a",
                root_call_id="root_a",
                tool_name="retrieval",
                output_data={"hits": ["a"]},
                status="completed",
                started_at=base_ts,
            )
        )

        with pytest.raises(ToolError, match=call_id):
            await get_cached_result(call_id, runtime=_runtime(conv_b))
    finally:
        await ConversationService.delete_conversation(conv_a)
        await ConversationService.delete_conversation(conv_b)


@pytest.mark.asyncio
async def test_unknown_call_id_raises():
    conv = await _conversation(
        title="miss",
    )
    conversation_id = conv.id

    try:
        with pytest.raises(ToolError, match="call_does_not_exist"):
            await get_cached_result("call_does_not_exist", runtime=_runtime(conversation_id))
    finally:
        await ConversationService.delete_conversation(conversation_id)
