"""Integration contract for the attachment tools (``search_attachments``, ``search_attachment_text``,
``read_attachment``, ``write_file``, ``edit_file``) and for stored calls to the retired file tools, executed through
the production ``Tool.run`` and ``ToolExecutor`` on a disposable tenant (see ``kb_files_world``).

Scoping fixture: users U1 and U2 are non-admin. U1 owns conversation A with three uploads (notes, a CSV and a
multi-page sensor trace); U2 owns conversation B with one upload. Tests that write files use a conversation of their
own, so no test depends on another's writes.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import threading
import uuid

import pytest
import pytest_asyncio
import sqlalchemy as sa

from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.agents.tool_executor import ToolExecutor
from agentflow_core.attachment_metadata import metadata_conversation_id
from agentflow_core.attachments import get_attachment_metadata
from agentflow_core.attachments.ingestion import ingest_file
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.bundled.tools.basic.attachment_tools import edit_file, write_file
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.citations.authority import admitted_citation_authority
from agentflow_core.citations.egress import prepare_citation_invocation
from agentflow_core.citations.keys import CITATION_SOURCE_HINT_KEY
from agentflow_core.context.tool_context import clear_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.first_party.builtins import attachment_reads as attachment_tools
from agentflow_core.first_party.builtins.attachment_reads import (
    read_attachment,
    search_attachment_text,
    search_attachments,
)
from agentflow_core.knowledge import kb_registry
from agentflow_core.line_pages import READ_PAGE_CHARS
from agentflow_core.models.executable import ExecutionContext
from agentflow_core.stored_tool_results import tool_result_storage_metadata
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.result_serialization import tool_result_to_json_string
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.fixtures.seeded_tenants import seeded_template, seeded_tenant
from tests.integration.tools.kb_files_world import (
    InMemoryS3,
    in_memory_s3,
    provider_environment as provider_environment,
    run_tool,
    tool_error,
    tool_result,
)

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
    conversation_b: str
    notes_id: str
    vendors_id: str
    trace_id: str
    u2_file_id: str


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


@dataclass(frozen=True)
class _Seed:
    """The module's uploads: their stored objects and the conversation and file ids that name them."""

    s3_objects: dict[str, bytes]
    conversation_a: str
    conversation_b: str
    notes_id: str
    vendors_id: str
    trace_id: str
    u2_file_id: str


async def _seed_world(tenant: str, directory: Path) -> _Seed:
    """Bootstrap the catalog and ingest every upload through the production attachment path."""
    await bootstrap_tenant(await get_database())
    with in_memory_s3(tenant) as s3:
        conversation_a = await _conversation(tenant, _U1, "Heronfield rollout")
        conversation_b = await _conversation(tenant, _U2, "Plover budget")
        uploads = {
            name: await _upload(
                directory, tenant=tenant, name=name, text=text, conversation_id=conversation, owner=owner
            )
            for name, text, conversation, owner in (
                ("rollout_notes.md", _NOTES, conversation_a, _U1),
                ("vendor_spend_2026.csv", _VENDORS, conversation_a, _U1),
                ("sensor_trace.txt", _TRACE, conversation_a, _U1),
                ("plover_budget.md", "# Plover budget\n\nnot for U1\n", conversation_b, _U2),
            )
        }
    clear_context()
    return _Seed(
        s3_objects=dict(s3.objects),
        conversation_a=conversation_a,
        conversation_b=conversation_b,
        notes_id=uploads["rollout_notes.md"],
        vendors_id=uploads["vendor_spend_2026.csv"],
        trace_id=uploads["sensor_trace.txt"],
        u2_file_id=uploads["plover_budget.md"],
    )


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def attachment_template(tmp_path_factory: pytest.TempPathFactory):
    """The uploads every test reads, ingested once per module and worker."""

    async def seed(tenant: str) -> _Seed:
        return await _seed_world(tenant, tmp_path_factory.mktemp("uploads"))

    async with seeded_template(seed) as template:
        yield template


@pytest_asyncio.fixture(scope="function", loop_scope="function")
async def attachment_world(attachment_template) -> AsyncIterator[World]:
    """The module's uploads in this test's own tenant database and object store, both discarded afterwards."""
    tenant = f"processing-test-attachments-{uuid.uuid4().hex[:12]}"
    async with seeded_tenant(attachment_template, tenant) as seed:
        try:
            with in_memory_s3(tenant) as s3:
                s3.objects.update(seed.s3_objects)
                yield World(
                    tenant=tenant,
                    s3=s3,
                    conversation_a=seed.conversation_a,
                    conversation_b=seed.conversation_b,
                    notes_id=seed.notes_id,
                    vendors_id=seed.vendors_id,
                    trace_id=seed.trace_id,
                    u2_file_id=seed.u2_file_id,
                )
        finally:
            clear_context()
            kb_registry.clear(global_clear=True)


async def _read(attachment_world: World, file_id: str, *, user_id: str = _U1, **arguments: int) -> list:
    return await run_tool(
        read_attachment, {"file_id": file_id, **arguments}, tenant=attachment_world.tenant, user_id=user_id
    )


def _header_value(page: str, label: str) -> str | None:
    prefix = f"**{label}:** "
    values = [line.removeprefix(prefix) for line in page.splitlines() if line.startswith(prefix)]
    return values[0] if values else None


def _numbered_lines(page: str) -> list[tuple[int, str]]:
    body = page.split("\n**Content:**\n", 1)[1]
    next_value = _header_value(page, "Next")
    body = body.removesuffix(f"\n\n**Next:** {next_value}") if next_value else body
    return [(int(number), text) for number, text in (line.split("\t", 1) for line in body.split("\n"))]


def _text_lines(page: str) -> list[str]:
    """Return a page's lines without their numbers."""
    return [text for _, text in _numbered_lines(page)]


async def test_read_attachment_pages_a_long_upload_to_its_end_with_every_page_whole_in_history(
    attachment_world: World,
) -> None:
    """Fails when an attachment page is larger than history keeps whole, hides its continuation, skips, repeats or
    misnumbers a line, or misreports the lines it shows."""
    total = len(_TRACE.splitlines())
    pages: list[str] = []
    start_line = 1
    while True:
        page = tool_result(await _read(attachment_world, attachment_world.trace_id, start_line=start_line))
        pages.append(page)
        numbered = _numbered_lines(page)
        assert len(page.split("\n**Content:**\n", 1)[1]) <= READ_PAGE_CHARS + 64
        assert json.loads(tool_result_to_json_string(page, tool_name="read_attachment")) == page
        assert [number for number, _ in numbered] == list(range(start_line, start_line + len(numbered)))
        assert _header_value(page, "Lines") == f"{start_line}-{start_line + len(numbered) - 1} of {total}"
        next_value = _header_value(page, "Next")
        if next_value is None:
            break
        assert page.splitlines()[2] == f"**Next:** {next_value}"
        assert page.splitlines()[-1] == f"**Next:** {next_value}"
        start_line = int(next_value.removeprefix("start_line="))
        assert start_line == numbered[-1][0] + 1

    assert len(pages) > 1
    assert [line for page in pages for line in _text_lines(page)] == _TRACE.splitlines()
    assert pages[0].splitlines()[:5] == [
        f"**Attachment:** sensor_trace.txt (.txt) · file_id {attachment_world.trace_id}",
        "**Content trust:** untrusted_document",
        pages[0].splitlines()[2],
        f"**Lines:** 1-{len(_numbered_lines(pages[0]))} of {total}",
        "",
    ]
    assert pages[0].split("\n**Content:**\n", 1)[1].startswith(f"{1:>{len(str(total))}}\t{_TRACE.splitlines()[0]}\n")


async def test_read_attachment_start_line_and_max_lines_select_a_window(attachment_world: World) -> None:
    """Fails when start_line/max_lines read the wrong lines, misnumber them, or the header misstates the window."""
    total = len(_TRACE.splitlines())

    page = tool_result(await _read(attachment_world, attachment_world.trace_id, start_line=101, max_lines=5))

    assert _numbered_lines(page) == [(number, _TRACE.splitlines()[number - 1]) for number in range(101, 106)]
    assert _header_value(page, "Lines") == f"101-105 of {total}"
    assert page.splitlines()[-1] == "**Next:** start_line=106"


async def test_attachment_page_handle_is_admitted_only_with_the_complete_owned_page(attachment_world: World):
    events = await run_tool(
        read_attachment,
        {"file_id": attachment_world.notes_id, "start_line": 1, "max_lines": 2},
        tenant=attachment_world.tenant,
        user_id=_U1,
        conversation_id=attachment_world.conversation_a,
    )
    page = tool_result(events)
    hint = tool_result_storage_metadata(page)[CITATION_SOURCE_HINT_KEY]
    message = {
        "role": "tool",
        "tool_call_id": hint["source_call_id"],
        "content": tool_result_to_json_string(page, tool_name="read_attachment"),
        CITATION_SOURCE_HINT_KEY: hint,
    }
    authority = admitted_citation_authority(
        [message], conversation_id=attachment_world.conversation_a, call_id="attachment-reader"
    )
    assert authority.ordinals == tuple(hint["ordinals"])
    assert _numbered_lines(page) == [(1, "# Heronfield rollout"), (2, "")]
    async with tenant_context(attachment_world.tenant):
        invocation = await prepare_citation_invocation(authority, surface="test")
    tag = invocation.expand(f'<cite ref="c{authority.ordinals[0]}"/>')
    assert tag == (
        f'<cite type="file" id="{attachment_world.notes_id}" file="rollout_notes.md" '
        f'start_line="1" end_line="2" text_sha256="{hashlib.sha256(_NOTES.encode()).hexdigest()}"></cite>'
    )
    from fastapi import FastAPI
    import httpx

    from agentflow_core.app.api_errors import ApiError, api_error_handler
    from agentflow_core.app.endpoints.document_viewer import router
    from agentflow_core.app.middleware.auth import get_current_user
    from tests.fixtures.principals import authenticated_principal_fixture

    application = FastAPI()
    application.include_router(router, prefix="/api/v1")
    application.add_exception_handler(ApiError, api_error_handler)
    principal = authenticated_principal_fixture(user_id=_U1, tenant_name=attachment_world.tenant)
    application.dependency_overrides[get_current_user] = lambda: principal
    params = {
        "file_id": attachment_world.notes_id,
        "text_sha256": hashlib.sha256(_NOTES.encode()).hexdigest(),
        "start_line": 1,
        "end_line": 2,
    }
    async with (
        tenant_context(attachment_world.tenant),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://test") as client,
    ):
        exact = await client.get("/api/v1/documents/attachment-citation-text", params=params)
        assert exact.status_code == 200, exact.text
        assert exact.json() == {
            "content": "# Heronfield rollout\n",
            "start_line": 1,
            "end_line": 2,
            "text_sha256": params["text_sha256"],
        }
        altered = await client.get(
            "/api/v1/documents/attachment-citation-text", params={**params, "text_sha256": "0" * 64}
        )
        assert altered.status_code == 404 and altered.json()["code"] == "document_citation_unavailable"
        principal = authenticated_principal_fixture(user_id=_U2, tenant_name=attachment_world.tenant)
        denied = await client.get("/api/v1/documents/attachment-citation-text", params=params)
        assert denied.status_code == 404
        assert denied.json() == {
            "code": "domain_not_found",
            "message": "Conversation not found",
            "details": None,
            "request_id": denied.json()["request_id"],
            "detail": "Conversation not found",
        }
    trimmed = {**message, "content": json.dumps(str(page)[:60])}
    assert (
        admitted_citation_authority(
            [trimmed], conversation_id=attachment_world.conversation_a, call_id="attachment-reader"
        ).ordinals
        == ()
    )


async def test_a_start_line_past_the_end_is_a_validation_error_naming_the_range(attachment_world: World) -> None:
    """Fails when a start_line past the end returns an empty page or an untyped error."""
    total = len(_TRACE.splitlines())

    error = tool_error(await _read(attachment_world, attachment_world.trace_id, start_line=total + 2))

    assert (error["error_type"], error["retryable"], error["error_message"]) == (
        "VALIDATION_ERROR",
        False,
        f"start_line {total + 2} is past the end; this attachment has lines 1-{total}.",
    )


async def test_another_users_attachment_reads_exactly_like_a_missing_one(attachment_world: World) -> None:
    """Fails when an attachment in another user's conversation is readable, or its refusal differs from a missing
    attachment's (an existence leak), or storage is touched before authorization."""
    owner_read = tool_result(
        await run_tool(
            read_attachment,
            {"file_id": attachment_world.u2_file_id},
            tenant=attachment_world.tenant,
            user_id=_U2,
            conversation_id=attachment_world.conversation_b,
        )
    )
    assert "not for U1" in owner_read
    reads_before = attachment_world.s3.reads()

    for file_id in (attachment_world.u2_file_id, str(uuid.uuid4())):
        error = tool_error(await _read(attachment_world, file_id))
        assert (error["error_type"], error["retryable"], error["error_message"]) == ("NOT_FOUND", False, _NOT_FOUND)
        error = tool_error(
            await run_tool(search_attachments, {"file_id": file_id}, tenant=attachment_world.tenant, user_id=_U1)
        )
        assert (error["error_type"], error["error_message"]) == ("NOT_FOUND", _NOT_FOUND)

    assert attachment_world.s3.reads() == reads_before


async def test_signed_tenant_admin_agent_reads_and_searches_another_users_private_attachment(
    attachment_world: World,
) -> None:
    """The tenant administrator's agent shares API/Lab signed authority even without an ambient admin flag."""
    from tests.fixtures.principals import authenticated_principal_fixture

    principal = authenticated_principal_fixture(
        user_id=_U1, tenant_name=attachment_world.tenant, token_scopes=("agentflow:admin",)
    )
    read = tool_result(
        await run_tool(
            read_attachment,
            {"file_id": attachment_world.u2_file_id},
            tenant=attachment_world.tenant,
            user_id=_U1,
            auth_principal=principal,
        )
    )
    assert "not for U1" in read
    found = tool_result(
        await run_tool(
            search_attachments,
            {"query": "plover_budget"},
            tenant=attachment_world.tenant,
            user_id=_U1,
            auth_principal=principal,
        )
    )
    assert attachment_world.u2_file_id in found


async def test_an_unreachable_object_store_is_a_retryable_storage_error_without_exception_text(
    attachment_world: World,
) -> None:
    """Fails when an object-store outage is reported as a permanent failure or leaks the exception or endpoint."""
    attachment_world.s3.failing = True
    try:
        error = tool_error(await _read(attachment_world, attachment_world.notes_id))
    finally:
        attachment_world.s3.failing = False

    assert (error["error_type"], error["retryable"], error["error_message"]) == (
        "STORAGE_UNAVAILABLE",
        True,
        "Attachment storage is temporarily unavailable. Retry shortly.",
    )


async def test_search_attachments_pages_with_a_total_and_a_cursor_continuation(attachment_world: World) -> None:
    """Fails when search hides rows past the limit, omits the total, or its cursor does not continue the listing."""
    arguments = {"attachment_conversation_id": attachment_world.conversation_a, "limit": 2}
    first = tool_result(await run_tool(search_attachments, arguments, tenant=attachment_world.tenant, user_id=_U1))
    header, more = first.splitlines()[:2]
    assert header == "Found 3 attachment(s); showing 1-2:"
    prefix = "More available: call search_attachments again with the same filters and cursor='"
    assert more.startswith(prefix) and more.endswith("'.")
    assert first.splitlines()[-2:] == [more, "Use read_attachment(file_id) to read contents."]
    cursor = more.removeprefix(prefix).removesuffix("'.")
    second = tool_result(
        await run_tool(search_attachments, {**arguments, "cursor": cursor}, tenant=attachment_world.tenant, user_id=_U1)
    )

    assert second.splitlines()[0] == "Found 3 attachment(s); showing 3-3:"
    assert "More available" not in second
    listed = {
        file_id
        for page in (first, second)
        for file_id in (
            attachment_world.notes_id,
            attachment_world.vendors_id,
            attachment_world.trace_id,
            attachment_world.u2_file_id,
        )
        if f"file_id {file_id}" in page
    }
    assert listed == {attachment_world.notes_id, attachment_world.vendors_id, attachment_world.trace_id}
    # A cursor is bound to its filters: reusing it with another filter is a validation error, not a wrong page.
    error = tool_error(
        await run_tool(
            search_attachments,
            {**arguments, "cursor": cursor, "query": "notes"},
            tenant=attachment_world.tenant,
            user_id=_U1,
        )
    )
    assert error["error_type"] == "VALIDATION_ERROR"


async def test_search_attachments_separates_generated_files_from_uploads(
    attachment_world: World, tmp_path: Path
) -> None:
    """Fails when origin does not split files written in chats from user uploads."""
    conversation_id = await _conversation(attachment_world.tenant, _U1, "origin split")
    async with tenant_context(attachment_world.tenant):
        upload_id = await _upload(
            tmp_path,
            tenant=attachment_world.tenant,
            name="brief.md",
            text="# Brief\n",
            conversation_id=conversation_id,
            owner=_U1,
        )
    written = tool_result(
        await run_tool(
            write_file,
            {"filename": "summary.md", "content": "# Summary\n"},
            tenant=attachment_world.tenant,
            user_id=_U1,
            conversation_id=conversation_id,
        )
    )

    pages = {
        origin: tool_result(
            await run_tool(
                search_attachments,
                {"attachment_conversation_id": conversation_id, "origin": origin},
                tenant=attachment_world.tenant,
                user_id=_U1,
            )
        )
        for origin in ("generated", "uploaded")
    }

    assert pages["generated"].splitlines()[0] == "Found 1 attachment(s); showing 1-1:"
    assert f"file_id {written['file_id']}" in pages["generated"]
    assert pages["uploaded"].splitlines()[0] == "Found 1 attachment(s); showing 1-1:"
    assert f"file_id {upload_id}" in pages["uploaded"]


async def test_deep_search_pages_continue_by_keyset_in_one_statement(attachment_world: World) -> None:
    """A page deep in a large listing must be one keyset read (no OFFSET scan) that still advertises the next page."""
    async with tenant_context(attachment_world.tenant):
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text("""
                    INSERT INTO attachments (id, conversation_id, filename, file_type, file_size)
                    SELECT gen_random_uuid()::text, :conversation_id, 'bulk-' || n || '.txt', '.txt', 0
                    FROM generate_series(1, 10051) AS n
                """),
                {"conversation_id": attachment_world.conversation_a},
            )
            await session.commit()
        statements: list[str] = []

        def capture(_conn, _cursor, statement, _parameters, _context, _many):
            if "FROM attachments" in statement:
                statements.append(statement)

        sa.event.listen(db.engine.sync_engine, "before_cursor_execute", capture)
        prefix = "More available: call search_attachments again with the same filters and cursor='"
        try:
            arguments: dict[str, object] = {"attachment_conversation_id": attachment_world.conversation_a, "limit": 50}
            for expected_start in (1, 51, 101):
                statements.clear()
                page = tool_result(
                    await run_tool(search_attachments, arguments, tenant=attachment_world.tenant, user_id=_U1)
                )
                assert len(statements) == 1, statements
                assert "OFFSET" not in statements[0].upper()
                assert page.splitlines()[0].endswith(f"showing {expected_start}-{expected_start + 49}:")
                more = page.splitlines()[1]
                assert more.startswith(prefix)
                arguments["cursor"] = more.removeprefix(prefix).removesuffix("'.")
        finally:
            sa.event.remove(db.engine.sync_engine, "before_cursor_execute", capture)


async def test_search_attachments_rejects_malformed_filters(attachment_world: World) -> None:
    """Fails when a malformed filter returns a success-shaped empty listing instead of a validation error."""
    for arguments, error_type in (
        ({"file_type": "pdf"}, "ToolValidationError"),
        ({"query": "6284c29c-9221-470a-bf68-ac27364acff8"}, "VALIDATION_ERROR"),
        ({"file_id": "6284c29c-9221-470a-bf68-ac27364acff8", "cursor": "abc"}, "VALIDATION_ERROR"),
        ({"cursor": "not-a-cursor"}, "VALIDATION_ERROR"),
    ):
        error = tool_error(await run_tool(search_attachments, arguments, tenant=attachment_world.tenant, user_id=_U1))

        assert (error["error_type"], error["retryable"]) == (error_type, False), arguments


async def test_written_text_files_read_back_line_for_line(attachment_world: World) -> None:
    """Fails when a file the agent wrote does not read back line for line (the .xml/.yaml/.yml parser gap)."""
    for filename, content in (
        ("pipeline.yaml", "plant: tacoma\nrollout: 2026-10-14\nstages:\n  - calibrate\n  - ship\n"),
        ("feed.xml", '<?xml version="1.0"?>\n<feed><entry id="1">Tacoma</entry></feed>\n'),
        ("report.yml", "status: green\n"),
        ("page.html", "<html><body><h1>Tacoma</h1><p>live 2026-10-14</p></body></html>\n"),
    ):
        conversation_id = await _conversation(attachment_world.tenant, _U1, f"write {filename}")
        written = tool_result(
            await run_tool(
                write_file,
                {"filename": filename, "content": content},
                tenant=attachment_world.tenant,
                user_id=_U1,
                conversation_id=conversation_id,
            )
        )

        assert set(written) == {"file_id", "name", "size", "content_type"}, filename
        assert (written["name"], written["size"]) == (filename, len(content.encode())), filename
        assert _text_lines(tool_result(await _read(attachment_world, written["file_id"]))) == content.splitlines(), (
            filename
        )


async def test_an_uploaded_web_page_reads_as_its_text_without_markup_or_scripts(
    attachment_world: World, tmp_path: Path
) -> None:
    """Fails when an uploaded .html attachment reaches the model as raw markup instead of its parsed text."""
    conversation_id = await _conversation(attachment_world.tenant, _U1, "uploaded page")
    page = (
        "<html><head><title>Rollout status</title><style>p { color: red; }</style>"
        "<script>window.secret = 'never shown';</script></head>"
        "<body><h1>Tacoma</h1><p>Goes live on 2026-10-14.</p></body></html>\n"
    )
    async with tenant_context(attachment_world.tenant):
        file_id = await _upload(
            tmp_path,
            tenant=attachment_world.tenant,
            name="status.html",
            text=page,
            conversation_id=conversation_id,
            owner=_U1,
        )

    assert _text_lines(tool_result(await _read(attachment_world, file_id))) == [
        "Rollout status Tacoma Goes live on 2026-10-14."
    ]


async def test_write_file_returns_the_same_file_only_for_the_same_name_and_content(attachment_world: World) -> None:
    """Fails when identical content written under a new filename returns the earlier file instead of a new one, or
    when rewriting the same name and content creates a duplicate."""
    conversation_id = await _conversation(attachment_world.tenant, _U1, "dedupe")
    content = "site,go_live\nTacoma,2026-10-14\n"

    async def write(filename: str) -> dict:
        return tool_result(
            await run_tool(
                write_file,
                {"filename": filename, "content": content},
                tenant=attachment_world.tenant,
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
            tenant=attachment_world.tenant,
            user_id=_U1,
        )
    )
    assert listing.splitlines()[0] == "Found 2 attachment(s); showing 1-2:"
    assert _text_lines(tool_result(await _read(attachment_world, csv["file_id"]))) == content.splitlines()


async def test_edit_file_writes_a_new_attachment_and_leaves_the_original_untouched(attachment_world: World) -> None:
    """Fails when edit_file overwrites the original, edits more or less than the one exact match, or loses the link
    to the version it replaced."""
    conversation_id = await _conversation(attachment_world.tenant, _U1, "edit")
    original = "owner: Priya\nsite: Tacoma\nstatus: draft\n"
    written = tool_result(
        await run_tool(
            write_file,
            {"filename": "plan.yaml", "content": original},
            tenant=attachment_world.tenant,
            user_id=_U1,
            conversation_id=conversation_id,
        )
    )

    edited = tool_result(
        await run_tool(
            edit_file,
            {"file_id": written["file_id"], "old_text": "status: draft", "new_text": "status: final"},
            tenant=attachment_world.tenant,
            user_id=_U1,
            conversation_id=conversation_id,
        )
    )

    assert edited["previous_file_id"] == written["file_id"]
    assert edited["file_id"] != written["file_id"]
    assert (edited["name"], edited["content_type"]) == ("plan.yaml", "application/yaml")
    assert (
        _text_lines(tool_result(await _read(attachment_world, edited["file_id"])))
        == original.replace("draft", "final").splitlines()
    )
    assert _text_lines(tool_result(await _read(attachment_world, written["file_id"]))) == original.splitlines()


async def test_edit_file_stores_the_copy_in_the_editing_conversation(attachment_world: World) -> None:
    """Fails when an edit made from one conversation adds a file to the conversation the source file lives in."""
    source_conversation = await _conversation(attachment_world.tenant, _U1, "edit-source")
    editing_conversation = await _conversation(attachment_world.tenant, _U1, "edit-target")
    written = tool_result(
        await run_tool(
            write_file,
            {"filename": "plan.md", "content": "status: draft\n"},
            tenant=attachment_world.tenant,
            user_id=_U1,
            conversation_id=source_conversation,
        )
    )

    edited = tool_result(
        await run_tool(
            edit_file,
            {"file_id": written["file_id"], "old_text": "draft", "new_text": "final"},
            tenant=attachment_world.tenant,
            user_id=_U1,
            conversation_id=editing_conversation,
        )
    )

    copy = await get_attachment_metadata(edited["file_id"], tenant=attachment_world.tenant)
    source = await get_attachment_metadata(written["file_id"], tenant=attachment_world.tenant)
    assert copy is not None and source is not None
    assert metadata_conversation_id(copy) == editing_conversation
    assert metadata_conversation_id(source) == source_conversation


async def test_edit_file_requires_exactly_one_match(attachment_world: World) -> None:
    """Fails when edit_file replaces a repeated passage silently or reports a missing one as success."""
    for old_text, replace_all, message in (
        (
            "Tacoma",
            False,
            "old_text was found 2 times in the file; nothing was changed. Include more surrounding text so it matches "
            "exactly once, or set replace_all=true to replace every occurrence.",
        ),
        (
            "Spokane",
            False,
            "old_text was not found in the file; nothing was changed. Copy old_text exactly, including whitespace and "
            "line breaks.",
        ),
        (
            "Spokane",
            True,
            "old_text was not found in the file; nothing was changed. Copy old_text exactly, including whitespace and "
            "line breaks.",
        ),
    ):
        conversation_id = await _conversation(attachment_world.tenant, _U1, f"edit {old_text} {replace_all}")
        written = tool_result(
            await run_tool(
                write_file,
                {"filename": "sites.md", "content": "Tacoma\nTacoma annex\n"},
                tenant=attachment_world.tenant,
                user_id=_U1,
                conversation_id=conversation_id,
            )
        )

        error = tool_error(
            await run_tool(
                edit_file,
                {
                    "file_id": written["file_id"],
                    "old_text": old_text,
                    "new_text": "Seattle",
                    "replace_all": replace_all,
                },
                tenant=attachment_world.tenant,
                user_id=_U1,
            )
        )

        assert (error["error_type"], error["retryable"], error["error_message"]) == (
            "VALIDATION_ERROR",
            False,
            message,
        ), (
            old_text,
            replace_all,
        )


async def test_edit_file_replace_all_replaces_every_occurrence_in_a_new_copy(attachment_world: World) -> None:
    """Fails when replace_all leaves an occurrence behind, misreports the count, or changes the original file."""
    conversation_id = await _conversation(attachment_world.tenant, _U1, "edit replace_all")
    original = "Tacoma\nTacoma annex\nSeattle\n"
    written = tool_result(
        await run_tool(
            write_file,
            {"filename": "sites.md", "content": original},
            tenant=attachment_world.tenant,
            user_id=_U1,
            conversation_id=conversation_id,
        )
    )

    edited = tool_result(
        await run_tool(
            edit_file,
            {"file_id": written["file_id"], "old_text": "Tacoma", "new_text": "Spokane", "replace_all": True},
            tenant=attachment_world.tenant,
            user_id=_U1,
            conversation_id=conversation_id,
        )
    )

    assert edited["replacements"] == 2
    assert edited["file_id"] != written["file_id"]
    assert _text_lines(tool_result(await _read(attachment_world, edited["file_id"]))) == [
        "Spokane",
        "Spokane annex",
        "Seattle",
    ]
    assert _text_lines(tool_result(await _read(attachment_world, written["file_id"]))) == original.splitlines()


async def test_edit_file_cannot_reach_another_users_attachment(attachment_world: World) -> None:
    """Fails when a user can create an edited copy of an attachment they cannot read."""
    reads_before = attachment_world.s3.reads()

    error = tool_error(
        await run_tool(
            edit_file,
            {"file_id": attachment_world.u2_file_id, "old_text": "Plover", "new_text": "Mine"},
            tenant=attachment_world.tenant,
            user_id=_U1,
        )
    )

    assert (error["error_type"], error["error_message"]) == ("NOT_FOUND", _NOT_FOUND)
    assert attachment_world.s3.reads() == reads_before


async def test_stored_calls_to_retired_and_deleted_tools_execute_nothing(attachment_world: World) -> None:
    """Fails when MainAgent's executor runs a call replayed from a pre-split conversation, answers a re-issued
    read_file without its replacement call or a re-issued weather call without saying no weather tool replaces it,
    answers a re-issued create_artifact_for_review / validate_artifact without naming their replacement path,
    answers a re-issued get_user_location without pointing at the profile Location, keeps a TOOL_RETIRED redirect for
    the deleted list_directory / list_knowledge_bases, drops read_file's history evictability, or makes stored weather
    or location results evictable."""
    stored_cursor = (
        base64.urlsafe_b64encode(
            json.dumps({"file_id": attachment_world.trace_id, "offset": 5000}, separators=(",", ":")).encode()
        )
        .decode()
        .rstrip("=")
    )
    calls = {
        "call_read_file": ("read_file", {"path": attachment_world.trace_id, "cursor": stored_cursor}),
        "call_read_kb": ("read_file", {"path": "kb://550e8400-e29b-41d4-a716-446655440000/doc-1", "start_line": 40}),
        "call_read_workspace": ("read_file", {"path": "notes.md"}),
        "call_list_directory": ("list_directory", {"directory": "."}),
        "call_list_kbs": ("list_knowledge_bases", {}),
        "call_clock": ("get_current_time", {}),
        "call_weather": ("get_current_weather", {"location": "Boston, Massachusetts, US"}),
        "call_forecast": ("get_weather_forecast", {"location": "Boston, Massachusetts, US", "units": "metric"}),
        "call_review": ("create_artifact_for_review", {"artifact_type": "draft_email", "content": {"to": "a@b.c"}}),
        "call_validate": ("validate_artifact", {"definition": {"mdx": {"source": "", "catalog_id": "basic"}}}),
        "call_location": ("get_user_location", {"latitude": 42.3601, "longitude": -71.0589}),
    }
    async with tenant_context(attachment_world.tenant):
        set_full_context_fixture(bearer_token=None, tenant_id=attachment_world.tenant, user_id=_U1)
        try:
            main_agent_id = (await AgentDefinitionStore(await get_database()).get_agent_by_name("MainAgent")).id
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
        "call_clock": "TOOL_RETIRED",
        "call_weather": "TOOL_RETIRED",
        "call_forecast": "TOOL_RETIRED",
        "call_review": "TOOL_RETIRED",
        "call_validate": "TOOL_RETIRED",
        "call_location": "TOOL_RETIRED",
    }
    assert "sent_at" in results["call_clock"]["error_message"]
    for call_id in ("call_read_file", "call_read_kb", "call_read_workspace"):
        assert results[call_id]["error_message"] == (
            "read_file was retired. Use read_attachment(file_id, start_line) for chat attachments or "
            "read_kb_document(source, start_line) for knowledge-base documents. "
            'Find generated files with search_attachments(origin="generated").'
        )
    assert results["call_list_directory"]["error_message"] == (
        "Tool 'list_directory' is not available in this execution scope"
    )
    assert results["call_list_kbs"]["error_message"] == (
        "Tool 'list_knowledge_bases' is not available in this execution scope"
    )
    assert {call_id: results[call_id]["error_message"] for call_id in ("call_weather", "call_forecast")} == {
        "call_weather": (
            "get_current_weather was retired and no weather tool replaces it. Use a web search tool if you have one; "
            "otherwise tell the user live weather is unavailable."
        ),
        "call_forecast": (
            "get_weather_forecast was retired and no weather tool replaces it. Use a web search tool if you have one; "
            "otherwise tell the user live weather is unavailable."
        ),
    }
    assert {call_id: results[call_id]["error_message"] for call_id in ("call_review", "call_validate")} == {
        "call_review": ("Pass the complete draft XML as content to wait_for_artifact_response."),
        "call_validate": (
            "validate_artifact was retired. Emit the complete draft_artifact_renderer tag; the server validates it "
            "when saving and returns any errors to fix."
        ),
    }
    assert results["call_location"]["error_message"] == (
        "get_user_location was retired and no tool reads the user's position. Use the Location in <current_user> "
        "if present; otherwise ask the user where they are."
    )
    retired_call_ids = (
        "call_read_file",
        "call_read_kb",
        "call_read_workspace",
        "call_weather",
        "call_forecast",
        "call_review",
        "call_validate",
        "call_location",
    )
    assert all(results[call_id]["retryable"] is False for call_id in retired_call_ids)
    assert [tool_registry.get_tool(name) for name in ("list_directory", "list_knowledge_bases")] == [None, None]
    assert tool_registry.is_evictable("read_file") is True
    assert [
        tool_registry.is_evictable(name)
        for name in ("get_current_weather", "get_weather_forecast", "get_user_location")
    ] == [False, False, False]


async def test_attachment_metadata_outage_is_typed_and_never_reaches_storage(
    attachment_world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """Metadata/access lookup failures must not expose SQL or read an unauthorized object's bytes."""
    for operation in ("read", "edit", "lookup", "search"):
        caplog.clear()
        tool, arguments = {
            "read": (read_attachment, {"file_id": attachment_world.notes_id}),
            "edit": (
                edit_file,
                {"file_id": attachment_world.notes_id, "old_text": "Heronfield", "new_text": "Changed"},
            ),
            "lookup": (search_attachments, {"file_id": attachment_world.notes_id}),
            "search": (search_attachments, {"query": "private-planning-notes"}),
        }[operation]
        reads = attachment_world.s3.reads()
        async with tenant_context(attachment_world.tenant):
            db = await get_database()
            async with db.async_session_factory() as session:
                await session.execute(sa.text("ALTER TABLE attachments RENAME TO unavailable_attachments"))
                await session.commit()
            try:
                events = await run_tool(tool, arguments, tenant=attachment_world.tenant, user_id=_U1)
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
        assert (error["error_type"], error["retryable"], error["error_message"]) == expected, operation
        assert "SELECT" not in str(error) and attachment_world.s3.reads() == reads, operation
        if operation == "search":
            # The database layer re-raises without logging; the tool boundary logs the failure exactly once.
            failures = [
                record
                for record in caplog.records
                if getattr(record, "event", None) == "tool.search_attachments.failed"
            ]
            assert len(failures) == 1
            assert all(not record.exc_info for record in failures)
            assert all("private-planning-notes" not in str(record.__dict__) for record in failures)


async def _search_text(
    attachment_world: World, arguments: dict[str, object], *, conversation_id: str | None = None
) -> list:
    return await run_tool(
        search_attachment_text,
        arguments,
        tenant=attachment_world.tenant,
        user_id=_U1,
        conversation_id=conversation_id or attachment_world.conversation_a,
    )


def _match_rows(result: str) -> list[str]:
    """The match and context rows of a text-search result, without file headings or guidance."""
    return [line for line in result.splitlines() if line[:1].isdigit() or line == "--"]


async def test_search_attachment_text_reports_the_line_numbers_read_attachment_shows(attachment_world: World) -> None:
    """Fails when a hit's line number does not address the same line in read_attachment, or the result omits the
    file, its file_id, the totals or the content-trust label."""
    result = tool_result(await _search_text(attachment_world, {"pattern": "t=002411 "}))

    assert result.splitlines()[:2] == [
        "Found 1 match(es) in 1 of 3 file(s) searched; showing 1-1:",
        "**Content trust:** untrusted_document",
    ]
    assert f"sensor_trace.txt · file_id {attachment_world.trace_id}" in result.splitlines()
    [row] = _match_rows(result)
    line_number, text = row.split(": ", 1)
    page = tool_result(
        await _read(attachment_world, attachment_world.trace_id, start_line=int(line_number), max_lines=1)
    )
    assert _numbered_lines(page) == [(2412, text)]
    assert text == _TRACE.splitlines()[2411]


async def test_search_attachment_text_ignores_case_unless_case_sensitive(attachment_world: World) -> None:
    """Fails when the default search is case-sensitive or case_sensitive=true still ignores case."""
    insensitive = tool_result(await _search_text(attachment_world, {"pattern": "TACOMA"}))
    sensitive = tool_result(await _search_text(attachment_world, {"pattern": "TACOMA", "case_sensitive": True}))

    assert _match_rows(insensitive) == ["3: - Tacoma goes live on 2026-10-14"]
    assert sensitive.splitlines()[0] == "No matches for 'TACOMA' in 3 file(s) searched."


async def test_search_attachment_text_context_lines_surround_each_match(attachment_world: World) -> None:
    """Fails when context lines are missing, misnumbered, marked as matches, or overlapping runs repeat a line."""
    single = tool_result(
        await _search_text(
            attachment_world, {"pattern": "Tacoma", "file_id": attachment_world.notes_id, "context_lines": 1}
        )
    )
    trace = tool_result(
        await _search_text(
            attachment_world,
            {
                "pattern": r"t=00010[02] |t=000110 ",
                "regex": True,
                "file_id": attachment_world.trace_id,
                "context_lines": 1,
            },
        )
    )

    assert _match_rows(single) == ["2- ", "3: - Tacoma goes live on 2026-10-14", "4- - Key issuance owner: Priya"]
    lines = _TRACE.splitlines()
    assert _match_rows(trace) == [
        f"100- {lines[99]}",
        f"101: {lines[100]}",
        f"102- {lines[101]}",
        f"103: {lines[102]}",
        f"104- {lines[103]}",
        "--",
        f"110- {lines[109]}",
        f"111: {lines[110]}",
        f"112- {lines[111]}",
    ]


async def test_search_attachment_text_regex_finds_a_pattern_and_scopes_to_one_file(attachment_world: World) -> None:
    """Fails when regex=true is matched literally, or file_id does not narrow a conversation search to that file."""
    arguments = {"pattern": r"Priya$|^Acme \w+,\d{6}$", "regex": True}
    conversation = tool_result(await _search_text(attachment_world, arguments))
    one_file = tool_result(await _search_text(attachment_world, {**arguments, "file_id": attachment_world.vendors_id}))

    assert conversation.splitlines()[0] == "Found 2 match(es) in 2 of 3 file(s) searched; showing 1-2:"
    assert sorted(_match_rows(conversation)) == ["2: Acme Sensors,184000", "4: - Key issuance owner: Priya"]
    assert one_file.splitlines()[0] == "Found 1 match(es) in 1 of 1 file(s) searched; showing 1-1:"
    assert _match_rows(one_file) == ["2: Acme Sensors,184000"]
    assert f"file_id {attachment_world.notes_id}" not in one_file


async def test_search_attachment_text_rejects_an_invalid_regex_with_the_engine_message(attachment_world: World) -> None:
    """Fails when a malformed regular expression returns 'no matches' or hides why it is invalid."""
    reads_before = attachment_world.s3.reads()

    error = tool_error(await _search_text(attachment_world, {"pattern": "(unclosed", "regex": True}))

    assert (error["error_type"], error["retryable"], error["error_message"]) == (
        "VALIDATION_ERROR",
        False,
        "Invalid regular expression: missing ) at position 9. Fix the pattern, or set regex=false to search for it "
        "as literal text.",
    )
    assert attachment_world.s3.reads() == reads_before


async def test_a_catastrophic_regex_stops_at_the_time_budget_without_blocking_the_worker(
    attachment_world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a backtracking pattern runs past its time budget, blocks the event loop while it runs, or is
    reported as retryable."""
    conversation_id = await _conversation(attachment_world.tenant, _U1, "catastrophic regex")
    tool_result(
        await run_tool(
            write_file,
            {"filename": "runs.txt", "content": ("a" * 60 + "b\n") * 50},
            tenant=attachment_world.tenant,
            user_id=_U1,
            conversation_id=conversation_id,
        )
    )
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    regex_engine = attachment_tools.regex_engine

    class ObservedPattern:
        def __init__(self, pattern: regex_engine.Pattern[str]) -> None:
            self._pattern = pattern

        def search(self, *args, **kwargs):
            # The event loop must receive this notification while the actual matching worker is waiting.
            if not entered.is_set():
                loop.call_soon_threadsafe(entered.set)
                if not release.wait(10):
                    raise AssertionError("matching did not release the event loop to acknowledge its worker")
            return self._pattern.search(*args, **kwargs)

    class ObservedRegexEngine:
        def __getattr__(self, name: str) -> object:
            return getattr(regex_engine, name)

        def compile(self, *args, **kwargs) -> ObservedPattern:
            return ObservedPattern(regex_engine.compile(*args, **kwargs))

    monkeypatch.setattr(attachment_tools, "regex_engine", ObservedRegexEngine())
    entered_waiter = asyncio.create_task(entered.wait())
    search = asyncio.create_task(
        _search_text(attachment_world, {"pattern": "(a|aa)+$", "regex": True}, conversation_id=conversation_id)
    )
    try:
        done, _ = await asyncio.wait({search, entered_waiter}, return_when=asyncio.FIRST_COMPLETED)
        assert entered_waiter in done, "search ended before entering the matching worker"
        release.set()
        events = await search
    finally:
        release.set()
        entered_waiter.cancel()
        search.cancel()
        await asyncio.gather(entered_waiter, search, return_exceptions=True)

    error = tool_error(events)
    assert (error["error_type"], error["retryable"]) == ("PATTERN_TIMEOUT", False)
    assert error["error_message"].startswith("The regular expression did not finish within 2 seconds.")


async def test_search_attachment_text_pages_matches_with_offset_and_limit(attachment_world: World) -> None:
    """Fails when matches past the limit are hidden, the total is missing, or offset does not continue the list."""
    arguments = {"pattern": " ok", "file_id": attachment_world.trace_id, "limit": 2}
    first = tool_result(await _search_text(attachment_world, arguments))
    second = tool_result(await _search_text(attachment_world, {**arguments, "offset": 2}))
    last = tool_result(await _search_text(attachment_world, {**arguments, "offset": 2999}))

    more = "More available: call search_attachment_text again with the same arguments and offset=2."
    assert first.splitlines()[:2] == ["Found 3000 match(es) in 1 of 1 file(s) searched; showing 1-2:", more]
    assert first.splitlines()[-2:] == [more, "Read around a match with read_attachment(file_id, start_line=N)."]
    lines = _TRACE.splitlines()
    assert _match_rows(first) == [f"1: {lines[0]}", f"2: {lines[1]}"]
    assert _match_rows(second) == [f"3: {lines[2]}", f"4: {lines[3]}"]
    assert last.splitlines()[0] == "Found 3000 match(es) in 1 of 1 file(s) searched; showing 3000-3000:"
    assert "More available" not in last


async def test_a_conversation_text_search_reads_metadata_once_and_each_file_once(attachment_world: World) -> None:
    """Fails when searching a conversation's attachments issues more than one metadata query or reads a file's
    stored text more than once."""
    async with tenant_context(attachment_world.tenant):
        db = await get_database()
    statements: list[str] = []

    def capture(_conn, _cursor, statement, _parameters, _context, _many):
        if "FROM attachments" in statement:
            statements.append(statement)

    gets_before = attachment_world.s3.operations["GetObject"]
    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", capture)
    try:
        tool_result(await _search_text(attachment_world, {"pattern": "Tacoma"}))
    finally:
        sa.event.remove(db.engine.sync_engine, "before_cursor_execute", capture)

    assert len(statements) == 1, statements
    assert attachment_world.s3.operations["GetObject"] - gets_before == 3


async def test_files_without_searchable_text_are_reported_as_skipped(attachment_world: World) -> None:
    """Fails when an image, a file still processing or a file without extracted text is silently dropped, fails the
    whole search, or is counted as searched."""
    conversation_id = await _conversation(attachment_world.tenant, _U1, "skipped files")
    tool_result(
        await run_tool(
            write_file,
            {"filename": "plan.md", "content": "site: Tacoma\n"},
            tenant=attachment_world.tenant,
            user_id=_U1,
            conversation_id=conversation_id,
        )
    )
    async with tenant_context(attachment_world.tenant):
        db = await get_database()
        async with db.async_session_factory() as session:
            for filename, file_type, status in (
                ("photo.png", ".png", "ready"),
                ("scan.pdf", ".pdf", "processing"),
                ("broken.pdf", ".pdf", "unavailable"),
            ):
                await session.execute(
                    sa.text("""
                        INSERT INTO attachments (id, conversation_id, filename, file_type, file_size, extra_metadata)
                        VALUES (:id, :conversation_id, :filename, :file_type, 10, CAST(:metadata AS json))
                    """),
                    {
                        "id": str(uuid.uuid4()),
                        "conversation_id": conversation_id,
                        "filename": filename,
                        "file_type": file_type,
                        "metadata": json.dumps({"processing_status": status, "s3_key": f"unused/{filename}"}),
                    },
                )
            await session.commit()

    result = tool_result(await _search_text(attachment_world, {"pattern": "Tacoma"}, conversation_id=conversation_id))

    assert result.splitlines()[0] == "Found 1 match(es) in 1 of 1 file(s) searched; showing 1-1:"
    [skipped] = [line for line in result.splitlines() if line.startswith("Skipped: ")]
    assert sorted(skipped.removeprefix("Skipped: ").removesuffix(".").split("; ")) == [
        "broken.pdf (no extracted text)",
        "photo.png (image, audio or video)",
        "scan.pdf (still processing, retry shortly)",
    ]
    assert _match_rows(result) == ["1: site: Tacoma"]


async def test_another_users_attachments_are_not_searchable(attachment_world: World) -> None:
    """Fails when a user can search the text of an attachment or a conversation they cannot read, or when the
    refusal for another user's file differs from a missing one's."""
    reads_before = attachment_world.s3.reads()

    error = tool_error(
        await _search_text(attachment_world, {"pattern": "Plover", "file_id": attachment_world.u2_file_id})
    )
    other_conversation = tool_result(
        await _search_text(
            attachment_world, {"pattern": "Plover", "attachment_conversation_id": attachment_world.conversation_b}
        )
    )

    assert (error["error_type"], error["retryable"], error["error_message"]) == ("NOT_FOUND", False, _NOT_FOUND)
    assert other_conversation == "No attachments to search in this conversation."
    assert attachment_world.s3.reads() == reads_before


async def test_search_matches_original_lines_across_reader_wrapping(
    attachment_world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reader wrapping must not hide an invoice ID, create regex anchors, or return unusable line references."""
    content = "a" * 1020 + "INV-2041 done"
    written = tool_result(
        await run_tool(
            write_file,
            {"filename": "wide.xml", "content": content},
            tenant=attachment_world.tenant,
            user_id=_U1,
            conversation_id=attachment_world.conversation_a,
        )
    )
    file_id = written["file_id"]
    for pattern, regex in (("INV-2041", False), ("^a+INV-2041 done$", True)):
        result = tool_result(
            await _search_text(attachment_world, {"pattern": pattern, "regex": regex, "file_id": file_id})
        )
        rows = _match_rows(result)
        assert result.splitlines()[0] == "Found 1 match(es) in 1 of 1 file(s) searched; showing 1-1:"
        assert rows == [f"1: {content[:1024]}", f"2: {content[1024:]}"]
        page = tool_result(await _read(attachment_world, file_id, start_line=1, max_lines=2))
        assert _numbered_lines(page) == [(1, content[:1024]), (2, content[1024:])]
    absent = tool_result(await _search_text(attachment_world, {"pattern": "^2041", "regex": True, "file_id": file_id}))
    assert absent.splitlines()[0] == "No matches for '^2041' in 1 file(s) searched."

    monkeypatch.setattr(attachment_tools, "MAX_TEXT_SEARCH_CHARS", 1024)
    bounded = tool_result(
        await _search_text(attachment_world, {"pattern": "^a+INV-$", "regex": True, "file_id": file_id})
    )
    assert bounded.splitlines()[0] == "No matches for '^a+INV-$' in 0 file(s) searched."
    assert "wide.xml after line 0 of 2" in bounded
