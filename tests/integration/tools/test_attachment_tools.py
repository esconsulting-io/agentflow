"""Integration contract for the attachment tools (``search_attachments``, ``read_attachment``, ``write_file``,
``edit_file``) and for stored calls to the retired file tools, executed through the production ``Tool.run`` and
``ToolExecutor`` on a disposable tenant (see ``kb_files_world``).

Scoping fixture: users U1 and U2 are non-admin. U1 owns conversation A with three uploads (notes, a CSV and a
multi-page sensor trace); U2 owns conversation B with one upload. Tests that write files use a conversation of their
own, so no test depends on another's writes.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
import json
from pathlib import Path
import uuid

import pytest
import pytest_asyncio
import sqlalchemy as sa

from framework.agents.agent_factory import AgentFactory
from framework.agents.tool_executor import ToolExecutor
from framework.attachments import get_attachment_metadata
from framework.attachments.ingestion import ingest_file
from framework.attachments.metadata import metadata_conversation_id
from framework.context.tool_context import clear_context
from framework.database.connection import get_database, tenant_context
from framework.models.executable import ExecutionContext
from framework.registry import tool_registry
from framework.services.conversation_service import ConversationService
from framework.tools.result_serialization import tool_result_fits_history
from framework.tools.retired import RETIRED_TOOLS
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.integration.tools.kb_files_world import (
    InMemoryS3,
    disposable_tenant,
    install_in_memory_s3,
    isolated_provider_environment,
    run_tool,
    tool_error,
    tool_result,
)
from tools.basic.attachment_tools import edit_file, read_attachment, search_attachments, write_file

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.asyncio(loop_scope="function"),
]

_U1 = canonical_test_user_id("attachment-tools-u1")
_U2 = canonical_test_user_id("attachment-tools-u2")
_NOTES = "# Heronfield rollout\n\n- Tacoma goes live on 2026-10-14\n- Key issuance owner: Priya\n"
_VENDORS = "vendor,spend_usd\nAcme Sensors,184000\nBlueGate,92000\nCoriolis Labs,41000\n"
# ~150k characters in short lines: several history-sized pages.
_TRACE = "".join(
    f"t={index:06d} sensor=HX-{index % 17:02d} reading={(index * 37) % 1000:04d} ok\n" for index in range(3000)
)
_NOT_FOUND = "Attachment not found. Use a file_id from an attached-document header or a search_attachments result."


@dataclass(frozen=True)
class World:
    tenant: str
    s3: InMemoryS3
    conversation_a: str
    notes_id: str
    vendors_id: str
    trace_id: str
    u2_file_id: str


@pytest.fixture(scope="module", autouse=True)
def _provider_environment() -> Iterator[None]:
    yield from isolated_provider_environment()


async def _upload(directory: Path, *, tenant: str, name: str, text: str, conversation_id: str, owner: str) -> str:
    path = directory / name
    path.write_text(text)
    result = await ingest_file(
        file_path=str(path),
        original_filename=name,
        agent_id="universal",
        conversation_id=conversation_id,
        tenant=tenant,
        uploaded_by_user_id=owner,
    )
    return result["file_id"]


async def _conversation(tenant: str, owner: str, title: str) -> str:
    async with tenant_context(tenant):
        conversation = await ConversationService.create_conversation(owner_user_id=owner, title=title)
    return conversation.id


@pytest_asyncio.fixture(scope="function", loop_scope="function")
async def world(tmp_path_factory: pytest.TempPathFactory) -> AsyncIterator[World]:
    async with disposable_tenant("processing-test-attachments-") as tenant:
        s3 = install_in_memory_s3(tenant)
        directory = tmp_path_factory.mktemp("uploads")
        conversation_a = await _conversation(tenant, _U1, "Heronfield rollout")
        conversation_b = await _conversation(tenant, _U2, "Plover budget")
        async with tenant_context(tenant):
            notes_id = await _upload(
                directory,
                tenant=tenant,
                name="rollout_notes.md",
                text=_NOTES,
                conversation_id=conversation_a,
                owner=_U1,
            )
            vendors_id = await _upload(
                directory,
                tenant=tenant,
                name="vendor_spend_2026.csv",
                text=_VENDORS,
                conversation_id=conversation_a,
                owner=_U1,
            )
            trace_id = await _upload(
                directory,
                tenant=tenant,
                name="sensor_trace.txt",
                text=_TRACE,
                conversation_id=conversation_a,
                owner=_U1,
            )
            u2_file_id = await _upload(
                directory,
                tenant=tenant,
                name="plover_budget.md",
                text="# Plover budget\n\nnot for U1\n",
                conversation_id=conversation_b,
                owner=_U2,
            )
        yield World(
            tenant=tenant,
            s3=s3,
            conversation_a=conversation_a,
            notes_id=notes_id,
            vendors_id=vendors_id,
            trace_id=trace_id,
            u2_file_id=u2_file_id,
        )


async def _read(world: World, file_id: str, cursor: str = "", *, user_id: str = _U1) -> list:
    return await run_tool(read_attachment, {"file_id": file_id, "cursor": cursor}, tenant=world.tenant, user_id=user_id)


def _header_value(page: str, label: str) -> str | None:
    prefix = f"**{label}:** "
    values = [line.removeprefix(prefix) for line in page.splitlines() if line.startswith(prefix)]
    return values[0] if values else None


def _content(page: str) -> str:
    body = page.split("\n**Content:**\n", 1)[1]
    next_cursor = _header_value(page, "Next cursor")
    return body.removesuffix(f"\n\n**Next cursor:** {next_cursor}") if next_cursor else body


async def test_read_attachment_pages_a_long_upload_to_its_end_with_every_page_whole_in_history(world: World) -> None:
    """Fails when an attachment page is larger than history keeps whole, hides its continuation, skips or repeats
    text, or misreports the characters it shows."""
    pages: list[str] = []
    cursor = ""
    while True:
        page = tool_result(await _read(world, world.trace_id, cursor))
        pages.append(page)
        assert tool_result_fits_history(page)
        cursor = _header_value(page, "Next cursor") or ""
        if not cursor:
            break
        assert page.splitlines()[2] == f"**Next cursor:** {cursor}"
        assert page.splitlines()[-1] == f"**Next cursor:** {cursor}"

    assert "".join(_content(page) for page in pages) == _TRACE
    assert len(pages) > 3
    assert pages[0].splitlines()[:5] == [
        f"**Attachment:** sensor_trace.txt (.txt) · file_id {world.trace_id}",
        f"**Showing:** chars 1-{len(_content(pages[0]))} of {len(_TRACE)}",
        pages[0].splitlines()[2],
        "**Content trust:** untrusted_document",
        "",
    ]
    # Every page but the last ends on a line boundary.
    assert all(_content(page).endswith("\n") for page in pages[:-1])


async def test_a_cursor_from_a_stored_read_file_result_resumes_in_read_attachment(world: World) -> None:
    """Fails when a continuation cursor persisted by the retired read_file no longer resumes the same attachment."""
    stored_cursor = (
        base64.urlsafe_b64encode(
            json.dumps({"file_id": world.trace_id, "offset": 5000}, separators=(",", ":")).encode()
        )
        .decode()
        .rstrip("=")
    )

    page = tool_result(await _read(world, world.trace_id, stored_cursor))

    content = _content(page)
    assert _TRACE[5000:].startswith(content)
    assert _header_value(page, "Showing") == f"chars 5001-{5000 + len(content)} of {len(_TRACE)}"


@pytest.mark.parametrize(
    ("cursor_payload", "message"),
    [
        ({"file_id": "notes", "offset": 0}, "cursor belongs to a different attachment; pass it with its own file_id"),
        ("past-end", "cursor is past the end of this attachment"),
    ],
)
async def test_a_cursor_for_another_file_or_past_the_end_is_a_validation_error(
    world: World, cursor_payload: object, message: str
) -> None:
    """Fails when a mismatched or exhausted cursor reads the wrong text instead of a VALIDATION_ERROR."""
    payload = (
        {"file_id": world.notes_id, "offset": 0}
        if cursor_payload != "past-end"
        else {"file_id": world.trace_id, "offset": len(_TRACE) + 1}
    )
    cursor = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")

    error = tool_error(await _read(world, world.trace_id, cursor))

    assert (error["error_type"], error["retryable"]) == ("VALIDATION_ERROR", False)
    assert error["error_message"].startswith(message)


async def test_another_users_attachment_reads_exactly_like_a_missing_one(world: World) -> None:
    """Fails when an attachment in another user's conversation is readable, or its refusal differs from a missing
    attachment's (an existence leak), or storage is touched before authorization."""
    reads_before = world.s3.reads()

    for file_id in (world.u2_file_id, str(uuid.uuid4())):
        error = tool_error(await _read(world, file_id))
        assert (error["error_type"], error["retryable"], error["error_message"]) == ("NOT_FOUND", False, _NOT_FOUND)
        error = tool_error(await run_tool(search_attachments, {"file_id": file_id}, tenant=world.tenant, user_id=_U1))
        assert (error["error_type"], error["error_message"]) == ("NOT_FOUND", _NOT_FOUND)

    assert world.s3.reads() == reads_before


async def test_an_unreachable_object_store_is_a_retryable_storage_error_without_exception_text(world: World) -> None:
    """Fails when an object-store outage is reported as a permanent failure or leaks the exception or endpoint."""
    world.s3.failing = True
    try:
        error = tool_error(await _read(world, world.notes_id))
    finally:
        world.s3.failing = False

    assert (error["error_type"], error["retryable"], error["error_message"]) == (
        "STORAGE_UNAVAILABLE",
        True,
        "Attachment storage is temporarily unavailable. Retry shortly.",
    )


async def test_search_attachments_pages_with_a_total_and_an_offset_continuation(world: World) -> None:
    """Fails when search hides rows past the limit, omits the total, or its offset does not continue the listing."""
    arguments = {"attachment_conversation_id": world.conversation_a, "limit": 2}
    first = tool_result(await run_tool(search_attachments, arguments, tenant=world.tenant, user_id=_U1))
    second = tool_result(
        await run_tool(search_attachments, {**arguments, "offset": 2}, tenant=world.tenant, user_id=_U1)
    )

    more = "More available: call search_attachments again with the same filters and offset=2."
    assert first.splitlines()[:2] == ["Found 3 attachment(s); showing 1-2:", more]
    assert first.splitlines()[-2:] == [more, "Use read_attachment(file_id) to read contents."]
    assert second.splitlines()[0] == "Found 3 attachment(s); showing 3-3:"
    assert "More available" not in second
    listed = {
        file_id
        for page in (first, second)
        for file_id in (world.notes_id, world.vendors_id, world.trace_id, world.u2_file_id)
        if f"file_id {file_id}" in page
    }
    assert listed == {world.notes_id, world.vendors_id, world.trace_id}


async def test_search_attachments_separates_generated_files_from_uploads(world: World, tmp_path: Path) -> None:
    """Fails when origin does not split files written in chats from user uploads."""
    conversation_id = await _conversation(world.tenant, _U1, "origin split")
    async with tenant_context(world.tenant):
        upload_id = await _upload(
            tmp_path, tenant=world.tenant, name="brief.md", text="# Brief\n", conversation_id=conversation_id, owner=_U1
        )
    written = tool_result(
        await run_tool(
            write_file,
            {"filename": "summary.md", "content": "# Summary\n"},
            tenant=world.tenant,
            user_id=_U1,
            conversation_id=conversation_id,
        )
    )

    pages = {
        origin: tool_result(
            await run_tool(
                search_attachments,
                {"attachment_conversation_id": conversation_id, "origin": origin},
                tenant=world.tenant,
                user_id=_U1,
            )
        )
        for origin in ("generated", "uploaded")
    }

    assert pages["generated"].splitlines()[0] == "Found 1 attachment(s); showing 1-1:"
    assert f"file_id {written['file_id']}" in pages["generated"]
    assert pages["uploaded"].splitlines()[0] == "Found 1 attachment(s); showing 1-1:"
    assert f"file_id {upload_id}" in pages["uploaded"]


async def test_search_pagination_never_advertises_an_offset_outside_its_schema(world: World) -> None:
    """A large authorized listing must stop at its offset bound and give usable narrowing guidance."""
    async with tenant_context(world.tenant):
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text("""
                    INSERT INTO attachments (id, conversation_id, filename, file_type, file_size, file_path)
                    SELECT gen_random_uuid()::text, :conversation_id, 'bulk-' || n || '.txt', '.txt', 0, 'unused'
                    FROM generate_series(1, 10051) AS n
                """),
                {"conversation_id": world.conversation_a},
            )
            await session.commit()
        statements: list[str] = []

        def capture(_conn, _cursor, statement, _parameters, _context, _many):
            if "FROM attachments" in statement:
                statements.append(statement)

        sa.event.listen(db.engine.sync_engine, "before_cursor_execute", capture)
        try:
            pages = []
            for limit in (1, 50):
                statements.clear()
                pages.append(
                    tool_result(
                        await run_tool(
                            search_attachments,
                            {"attachment_conversation_id": world.conversation_a, "offset": 10000, "limit": limit},
                            tenant=world.tenant,
                            user_id=_U1,
                        )
                    )
                )
                assert len(statements) == 1, statements
        finally:
            sa.event.remove(db.engine.sync_engine, "before_cursor_execute", capture)
    for page in pages:
        assert "More available:" not in page
        assert (
            "Pagination limit reached. Narrow query, conversation, file_type or origin and restart with offset=0."
            in page
        )


@pytest.mark.parametrize(
    ("arguments", "error_type"),
    [
        ({"file_type": "pdf"}, "ToolValidationError"),
        ({"query": "6284c29c-9221-470a-bf68-ac27364acff8"}, "VALIDATION_ERROR"),
        ({"file_id": "6284c29c-9221-470a-bf68-ac27364acff8", "offset": 10}, "VALIDATION_ERROR"),
    ],
)
async def test_search_attachments_rejects_malformed_filters(
    world: World, arguments: dict[str, object], error_type: str
) -> None:
    """Fails when a malformed filter returns a success-shaped empty listing instead of a validation error."""
    error = tool_error(await run_tool(search_attachments, arguments, tenant=world.tenant, user_id=_U1))

    assert (error["error_type"], error["retryable"]) == (error_type, False)


@pytest.mark.parametrize(
    ("filename", "content"),
    [
        ("pipeline.yaml", "plant: tacoma\nrollout: 2026-10-14\nstages:\n  - calibrate\n  - ship\n"),
        ("feed.xml", '<?xml version="1.0"?>\n<feed><entry id="1">Tacoma</entry></feed>\n'),
        ("report.yml", "status: green\n"),
        ("page.html", "<html><body><h1>Tacoma</h1><p>live 2026-10-14</p></body></html>\n"),
    ],
)
async def test_written_text_files_read_back_byte_for_byte(world: World, filename: str, content: str) -> None:
    """Fails when a file the agent wrote cannot be read back exactly (the .xml/.yaml/.yml parser gap)."""
    conversation_id = await _conversation(world.tenant, _U1, f"write {filename}")
    written = tool_result(
        await run_tool(
            write_file,
            {"filename": filename, "content": content},
            tenant=world.tenant,
            user_id=_U1,
            conversation_id=conversation_id,
        )
    )

    assert set(written) == {"file_id", "name", "size", "content_type"}
    assert (written["name"], written["size"]) == (filename, len(content.encode()))
    assert _content(tool_result(await _read(world, written["file_id"]))) == content


async def test_an_uploaded_web_page_reads_as_its_text_without_markup_or_scripts(world: World, tmp_path: Path) -> None:
    """Fails when an uploaded .html attachment reaches the model as raw markup instead of its parsed text."""
    conversation_id = await _conversation(world.tenant, _U1, "uploaded page")
    page = (
        "<html><head><title>Rollout status</title><style>p { color: red; }</style>"
        "<script>window.secret = 'never shown';</script></head>"
        "<body><h1>Tacoma</h1><p>Goes live on 2026-10-14.</p></body></html>\n"
    )
    async with tenant_context(world.tenant):
        file_id = await _upload(
            tmp_path, tenant=world.tenant, name="status.html", text=page, conversation_id=conversation_id, owner=_U1
        )

    assert _content(tool_result(await _read(world, file_id))) == "Rollout status Tacoma Goes live on 2026-10-14."


async def test_write_file_returns_the_same_file_only_for_the_same_name_and_content(world: World) -> None:
    """Fails when identical content written under a new filename returns the earlier file instead of a new one, or
    when rewriting the same name and content creates a duplicate."""
    conversation_id = await _conversation(world.tenant, _U1, "dedupe")
    content = "site,go_live\nTacoma,2026-10-14\n"

    async def write(filename: str) -> dict:
        return tool_result(
            await run_tool(
                write_file,
                {"filename": filename, "content": content},
                tenant=world.tenant,
                user_id=_U1,
                conversation_id=conversation_id,
            )
        )

    markdown = await write("rollout.md")
    csv = await write("rollout.csv")
    markdown_again = await write("rollout.md")

    assert (csv["name"], csv["content_type"]) == ("rollout.csv", "text/csv")
    assert csv["file_id"] != markdown["file_id"]
    assert markdown_again == markdown
    listing = tool_result(
        await run_tool(
            search_attachments,
            {"attachment_conversation_id": conversation_id, "origin": "generated"},
            tenant=world.tenant,
            user_id=_U1,
        )
    )
    assert listing.splitlines()[0] == "Found 2 attachment(s); showing 1-2:"
    assert _content(tool_result(await _read(world, csv["file_id"]))) == content


async def test_edit_file_writes_a_new_attachment_and_leaves_the_original_untouched(world: World) -> None:
    """Fails when edit_file overwrites the original, edits more or less than the one exact match, or loses the link
    to the version it replaced."""
    conversation_id = await _conversation(world.tenant, _U1, "edit")
    original = "owner: Priya\nsite: Tacoma\nstatus: draft\n"
    written = tool_result(
        await run_tool(
            write_file,
            {"filename": "plan.yaml", "content": original},
            tenant=world.tenant,
            user_id=_U1,
            conversation_id=conversation_id,
        )
    )

    edited = tool_result(
        await run_tool(
            edit_file,
            {"file_id": written["file_id"], "old_text": "status: draft", "new_text": "status: final"},
            tenant=world.tenant,
            user_id=_U1,
            conversation_id=conversation_id,
        )
    )

    assert edited["previous_file_id"] == written["file_id"]
    assert edited["file_id"] != written["file_id"]
    assert (edited["name"], edited["content_type"]) == ("plan.yaml", "application/yaml")
    assert _content(tool_result(await _read(world, edited["file_id"]))) == original.replace("draft", "final")
    assert _content(tool_result(await _read(world, written["file_id"]))) == original


async def test_edit_file_stores_the_copy_in_the_editing_conversation(world: World) -> None:
    """Fails when an edit made from one conversation adds a file to the conversation the source file lives in."""
    source_conversation = await _conversation(world.tenant, _U1, "edit-source")
    editing_conversation = await _conversation(world.tenant, _U1, "edit-target")
    written = tool_result(
        await run_tool(
            write_file,
            {"filename": "plan.md", "content": "status: draft\n"},
            tenant=world.tenant,
            user_id=_U1,
            conversation_id=source_conversation,
        )
    )

    edited = tool_result(
        await run_tool(
            edit_file,
            {"file_id": written["file_id"], "old_text": "draft", "new_text": "final"},
            tenant=world.tenant,
            user_id=_U1,
            conversation_id=editing_conversation,
        )
    )

    copy = await get_attachment_metadata(edited["file_id"], tenant=world.tenant)
    source = await get_attachment_metadata(written["file_id"], tenant=world.tenant)
    assert copy is not None and source is not None
    assert metadata_conversation_id(copy) == editing_conversation
    assert metadata_conversation_id(source) == source_conversation


@pytest.mark.parametrize(
    ("old_text", "message"),
    [
        ("Tacoma", "old_text occurs 2 times in the file; it must match exactly once. Include more surrounding text."),
        ("Spokane", "old_text was not found in the file; it must match exactly once. Include more surrounding text."),
    ],
)
async def test_edit_file_requires_exactly_one_match(world: World, old_text: str, message: str) -> None:
    """Fails when edit_file replaces a repeated passage silently or reports a missing one as success."""
    conversation_id = await _conversation(world.tenant, _U1, f"edit {old_text}")
    written = tool_result(
        await run_tool(
            write_file,
            {"filename": "sites.md", "content": "Tacoma\nTacoma annex\n"},
            tenant=world.tenant,
            user_id=_U1,
            conversation_id=conversation_id,
        )
    )

    error = tool_error(
        await run_tool(
            edit_file,
            {"file_id": written["file_id"], "old_text": old_text, "new_text": "Seattle"},
            tenant=world.tenant,
            user_id=_U1,
        )
    )

    assert (error["error_type"], error["retryable"], error["error_message"]) == ("VALIDATION_ERROR", False, message)


async def test_edit_file_cannot_reach_another_users_attachment(world: World) -> None:
    """Fails when a user can create an edited copy of an attachment they cannot read."""
    reads_before = world.s3.reads()

    error = tool_error(
        await run_tool(
            edit_file,
            {"file_id": world.u2_file_id, "old_text": "Plover", "new_text": "Mine"},
            tenant=world.tenant,
            user_id=_U1,
        )
    )

    assert (error["error_type"], error["error_message"]) == ("NOT_FOUND", _NOT_FOUND)
    assert world.s3.reads() == reads_before


async def test_stored_calls_to_retired_and_deleted_tools_execute_nothing(world: World) -> None:
    """Fails when MainAgent's executor runs a call replayed from a pre-split conversation, answers a re-issued
    read_file without its replacement call, keeps a TOOL_RETIRED redirect for the deleted list_directory /
    list_knowledge_bases, or drops read_file's history evictability."""
    stored_cursor = (
        base64.urlsafe_b64encode(
            json.dumps({"file_id": world.trace_id, "offset": 5000}, separators=(",", ":")).encode()
        )
        .decode()
        .rstrip("=")
    )
    calls = {
        "call_read_file": ("read_file", {"path": world.trace_id, "cursor": stored_cursor}),
        "call_read_kb": ("read_file", {"path": "kb://550e8400-e29b-41d4-a716-446655440000/doc-1", "start_line": 40}),
        "call_read_workspace": ("read_file", {"path": "notes.md"}),
        "call_list_directory": ("list_directory", {"directory": "."}),
        "call_list_kbs": ("list_knowledge_bases", {}),
    }
    async with tenant_context(world.tenant):
        set_full_context_fixture(bearer_token=None, tenant_id=world.tenant, user_id=_U1)
        try:
            main_agent_id = (await (await get_database()).get_agent_by_name("MainAgent")).id
            agent = await AgentFactory.create_from_db(main_agent_id)
            executor = ToolExecutor(
                tool_manager=agent.tool_manager,
                memory_manager=agent.memory_manager,
                agent_name=agent.name,
                agent_id=main_agent_id,
                allowed_tool_names=agent._tool_names_from_definitions(agent.tool_manager.list_tools()),
            )
            context = ExecutionContext(call_id="root-call", root_call_id="root-call")
            tool_calls = [
                {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}
                for call_id, (name, arguments) in calls.items()
            ]
            [event async for event in executor.execute(tool_calls=tool_calls, context=context)]
        finally:
            clear_context()

    results = {
        message["tool_call_id"]: json.loads(message["content"])
        for message in context.conversation_history
        if message.get("role") == "tool"
    }
    assert {call_id: result["error_type"] for call_id, result in results.items()} == {
        "call_read_file": "TOOL_RETIRED",
        "call_read_kb": "TOOL_RETIRED",
        "call_read_workspace": "TOOL_RETIRED",
        "call_list_directory": "ValueError",
        "call_list_kbs": "ValueError",
    }
    assert results["call_read_file"]["error_message"] == (
        f'read_file was retired. Read this attachment with read_attachment(file_id="{world.trace_id}", '
        f'cursor="{stored_cursor}").'
    )
    assert results["call_read_kb"]["error_message"] == (
        "read_file was retired. Read knowledge-base documents with "
        'read_kb_document(source="kb://550e8400-e29b-41d4-a716-446655440000/doc-1", start_line=40).'
    )
    assert results["call_read_workspace"]["error_message"] == (
        "read_file was retired, and workspace files no longer exist. Files you wrote are attachments: list them "
        'with search_attachments(origin="generated") and read one with read_attachment(file_id).'
    )
    assert results["call_list_directory"]["error_message"] == (
        "Tool 'list_directory' is not available in this execution scope"
    )
    assert results["call_list_kbs"]["error_message"] == (
        "Tool 'list_knowledge_bases' is not available in this execution scope"
    )
    assert all(result["retryable"] is False for call_id, result in results.items() if call_id.startswith("call_read"))
    assert set(RETIRED_TOOLS) == {"read_file"}
    assert [tool_registry.get_tool(name) for name in ("list_directory", "list_knowledge_bases")] == [None, None]
    assert tool_registry.is_evictable("read_file") is True


@pytest.mark.parametrize("operation", ["read", "edit", "lookup", "search"])
async def test_attachment_metadata_outage_is_typed_and_never_reaches_storage(
    world: World, operation: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Metadata/access lookup failures must not expose SQL or read an unauthorized object's bytes."""
    tool, arguments = {
        "read": (read_attachment, {"file_id": world.notes_id}),
        "edit": (edit_file, {"file_id": world.notes_id, "old_text": "Heronfield", "new_text": "Changed"}),
        "lookup": (search_attachments, {"file_id": world.notes_id}),
        "search": (search_attachments, {"query": "private-planning-notes"}),
    }[operation]
    reads = world.s3.reads()
    async with tenant_context(world.tenant):
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(sa.text("ALTER TABLE attachments RENAME TO unavailable_attachments"))
            await session.commit()
        try:
            events = await run_tool(tool, arguments, tenant=world.tenant, user_id=_U1)
        finally:
            async with db.async_session_factory() as session:
                await session.execute(sa.text("ALTER TABLE unavailable_attachments RENAME TO attachments"))
                await session.commit()
    error = tool_error(events)
    expected = (
        (
            "EXECUTION_ERROR",
            True,
            "Attachment search is temporarily unavailable. Retry once; if it fails again, tell the user.",
        )
        if operation == "search"
        else ("STORAGE_UNAVAILABLE", True, "Attachment metadata is temporarily unavailable. Retry shortly.")
    )
    assert (error["error_type"], error["retryable"], error["error_message"]) == expected
    assert "SELECT" not in str(error) and world.s3.reads() == reads
    if operation == "search":
        failures = [
            record
            for record in caplog.records
            if getattr(record, "event", None) in {"tool.search_attachments.failed", "attachments.search.failed"}
            or record.getMessage().startswith("Failed to search attachments:")
        ]
        assert len(failures) == 2
        assert all(record.exc_info is None for record in failures)
        assert all("private-planning-notes" not in str(record.__dict__) for record in failures)
