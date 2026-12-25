"""Integration contract for the wiki tools (load_wiki, write_wiki, edit_wiki, move_wiki, delete_wiki) executed through
``Tool.run`` on the shared memory and wiki harness (``memory_wiki_harness``)."""

from __future__ import annotations

from datetime import datetime
import json
from typing import Any

import pytest
import sqlalchemy as sa

from agentflow_core.bundled.tools.wiki.wiki_tools import delete_wiki, edit_wiki, load_wiki, move_wiki, write_wiki
from agentflow_core.context.tool_context import clear_context
from agentflow_core.conversations import history_rebuilder
from agentflow_core.conversations.history_rebuilder import serialize_tool_call_arguments
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.database.migration_models import Conversation, ConversationPart
from agentflow_core.execution import runtime_partition
from agentflow_core.execution.runtime_partition import PERSONAL_SCOPE_REQUIRED_DETAIL
from agentflow_core.models.approval_models import ApprovalStatus
from agentflow_core.stored_tool_results import tool_result_storage_metadata, tool_result_to_storage
from agentflow_core.tools.runtime_context import ToolExecutionContext, ToolRuntimeContext
from agentflow_core.wiki import MAX_WIKI_PAGE_CHARS
from agentflow_core.wiki.wiki_service import wiki_version_token
from tests.integration.tools.memory_wiki_harness import Tenant, error_summary, tool_error, tool_result

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.asyncio(loop_scope="module"),
]

_FIND_PAGE_HINT = "Use load_wiki(action='list' or action='search') to find the path."


def _ts(value: datetime) -> str:
    return wiki_version_token(value)


def _conflict(path: str, current: datetime, unchanged: str) -> tuple[str, str, bool]:
    return (
        "WIKI_PAGE_CONFLICT",
        f"{path} changed after you read it (current updated_at {_ts(current)}); {unchanged}. Re-read it with "
        "load_wiki(action='read') and retry with the new updated_at if the change still applies.",
        False,
    )


def _not_found(path: str, unchanged: str) -> tuple[str, str, bool]:
    return ("WIKI_PAGE_NOT_FOUND", f"Wiki page not found: {path}; {unchanged}. {_FIND_PAGE_HINT}", False)


def _updated_at(result: str) -> str:
    [line] = [line for line in result.splitlines() if line.startswith("updated_at: ")]
    return line.removeprefix("updated_at: ")


async def test_load_wiki_reads_lists_and_searches(tenant: Tenant) -> None:
    """Fails when a read, list or search result changes shape, a cursor does not continue a listing or search, a path
    match renders as 'path:0', or a missing page is not a typed not-found error with a next step."""
    home = await tenant.seed_page("home.md", "# Home\nSee projects/acme.md for the renewal.")
    acme = await tenant.seed_page("projects/acme.md", "# Acme\nOwner: Priya\nRenewal closes September 30.")
    await tenant.seed_page("projects/globex.md", "# Globex\nRenewal is in May.")
    await tenant.seed_page("projects/initech.md", "# Initech\nNo renewal yet.")

    assert tool_result(await tenant.run(load_wiki, {}, conversation_id=None)) == (
        f"path: home.md\nupdated_at: {_ts(home['updated_at'])}\n\n{home['content']}"
    )
    assert tool_result(
        await tenant.run(load_wiki, {"action": "read", "path": "projects/acme.md"}, conversation_id=None)
    ) == (f"path: projects/acme.md\nupdated_at: {_ts(acme['updated_at'])}\n\n{acme['content']}")

    first = tool_result(await tenant.run(load_wiki, {"action": "list", "path": "projects", "limit": 2}))
    lines = first.splitlines()
    assert lines[:3] == [
        "entries:",
        f"- projects/acme.md ({len(acme['content'])} chars, updated_at {_ts(acme['updated_at'])})",
        lines[2],
    ]
    assert lines[2].startswith("- projects/globex.md (")
    assert lines[3] == "has_more: true"
    cursor = lines[4].removeprefix("next_cursor: ")
    second = tool_result(
        await tenant.run(load_wiki, {"action": "list", "path": "projects", "limit": 2, "cursor": cursor})
    )
    assert second.splitlines()[1].startswith("- projects/initech.md (")
    assert "has_more: false" in second

    search = tool_result(await tenant.run(load_wiki, {"action": "search", "query": "acme"}))
    assert search.splitlines()[:4] == [
        "matches:",
        "- home.md:2: See projects/acme.md for the renewal.",
        "- projects/acme.md (path match)",
        "- projects/acme.md:1: # Acme",
    ]
    paged = tool_result(await tenant.run(load_wiki, {"action": "search", "query": "renewal", "limit": 2}))
    search_cursor = [line for line in paged.splitlines() if line.startswith("next_cursor: ")][0].split(": ", 1)[1]
    rest = tool_result(
        await tenant.run(load_wiki, {"action": "search", "query": "renewal", "limit": 2, "cursor": search_cursor})
    )
    assert "- projects/globex.md:2: Renewal is in May." in rest

    phrase = tool_result(await tenant.run(load_wiki, {"action": "search", "query": "Renewal is"}))
    assert phrase.splitlines() == [
        "matches:",
        "- projects/globex.md:2: Renewal is in May.",
        "has_more: false",
        "next_cursor: null",
    ]

    missing = tool_error(await tenant.run(load_wiki, {"action": "read", "path": "projects/missing.md"}))
    assert error_summary(missing) == (
        "WIKI_PAGE_NOT_FOUND",
        f"Wiki page not found: projects/missing.md. {_FIND_PAGE_HINT}",
        False,
    )


async def test_load_wiki_rejects_invalid_arguments(tenant: Tenant) -> None:
    """Fails when a directory read, a traversal path, an over-wide search, a read limit, a search without query or a
    retired read-paging argument is accepted or not reported with its error type."""
    cases: list[tuple[dict[str, Any], str]] = [
        (
            {"action": "read", "path": "projects"},
            "path for action='read' must end with .md; use action='list' to browse a directory.",
        ),
        ({"action": "read", "path": "../x.md"}, "path cannot contain empty, '.', or '..' segments"),
        ({"action": "search", "query": "acme", "limit": 51}, "limit cannot exceed 50"),
    ]
    for arguments, message in cases:
        error = tool_error(await tenant.run(load_wiki, arguments))
        assert error_summary(error) == ("VALIDATION_ERROR", message, False), arguments
    # Applicability rules are declared with AppliesWhen and enforced at the tool boundary.
    boundary_cases: list[tuple[dict[str, Any], str]] = [
        ({"action": "read", "limit": 5}, "limit is only valid when action is one of 'list', 'search'"),
        ({"action": "search"}, "query is required when action is 'search'"),
        ({"action": "list", "query": "acme"}, "query is only valid when action is 'search'"),
        ({"action": "read", "path": "projects/acme.md", "start_char": 4096}, "start_char"),
        ({"action": "read", "path": "projects/acme.md", "max_chars": 4096}, "max_chars"),
        (
            {"action": "read", "path": "projects/acme.md", "expected_updated_at": "2026-10-02T02:12:16"},
            "expected_updated_at",
        ),
    ]
    for arguments, rule in boundary_cases:
        error = tool_error(await tenant.run(load_wiki, arguments))
        error_type, message, retryable = error_summary(error)
        assert (error_type, retryable) == ("ToolValidationError", False), arguments
        assert rule in message, arguments


async def test_load_wiki_is_isolated_by_user_and_partition(tenant: Tenant) -> None:
    """Fails when load_wiki reads or searches another user's or another partition's pages, or acts for the ambient
    user instead of the runtime user."""
    await tenant.seed_page("projects/zephyr.md", "Zephyr secret of another user.", owner=tenant.other_user_id)
    await tenant.seed_page("projects/zephyr.md", "Zephyr in another partition.", partition="external:account:other")

    missing = tool_error(
        await tenant.run(
            load_wiki, {"action": "read", "path": "projects/zephyr.md"}, ambient_user_id=tenant.other_user_id
        )
    )
    assert missing["error_type"] == "WIKI_PAGE_NOT_FOUND"
    search = tool_result(
        await tenant.run(load_wiki, {"action": "search", "query": "Zephyr"}, ambient_user_id=tenant.other_user_id)
    )
    assert search.splitlines()[:2] == ["matches:", "(none)"]


async def test_write_wiki_creates_and_replaces(tenant: Tenant) -> None:
    """Fails when a create or a CAS replace does not persist exactly the content, a replace drops created_at, or the
    result does not carry the new updated_at."""
    created = tool_result(await tenant.run(write_wiki, {"path": "notes/release.md", "content": "# Release\n1. Freeze"}))
    row = await tenant.page("notes/release.md")
    assert row is not None
    assert created == f"Wiki page saved: notes/release.md\nupdated_at: {_ts(row['updated_at'])}"
    assert row["content"] == "# Release\n1. Freeze"

    replaced = tool_result(
        await tenant.run(
            write_wiki,
            {
                "path": "notes/release.md",
                "content": "# Release\n1. Freeze\n2. Tag",
                "expected_updated_at": _updated_at(created),
            },
        )
    )
    after = await tenant.page("notes/release.md")
    assert after is not None
    assert replaced == f"Wiki page saved: notes/release.md\nupdated_at: {_ts(after['updated_at'])}"
    assert (after["content"], after["created_at"]) == ("# Release\n1. Freeze\n2. Tag", row["created_at"])
    assert after["updated_at"] > row["updated_at"]


async def test_write_wiki_rejections_change_nothing(tenant: Tenant) -> None:
    """Fails when a create over an existing page, a stale or vanished replace token, or an invalid path or content is
    reported on the success channel, changes a row, or echoes page text in the error inputs."""
    seeded = await tenant.seed_page("projects/acme.md", "# Acme\nOwner: Priya")
    await tenant.seed_page("projects/acme.md", "# Acme (other user)", owner=tenant.other_user_id)
    before = await tenant.page("projects/acme.md")
    others_before = await tenant.page("projects/acme.md", owner=tenant.other_user_id)

    exists = tool_error(await tenant.run(write_wiki, {"path": "projects/acme.md", "content": "# Clobber"}))
    assert error_summary(exists) == (
        "WIKI_PAGE_EXISTS",
        "Wiki page already exists: projects/acme.md; nothing was written. To replace it, read it with "
        "load_wiki(action='read') and pass its updated_at as expected_updated_at; or choose another path.",
        False,
    )
    assert exists["error_info"]["inputs"]["content"] == "<omitted 9 chars>"

    stale = tool_error(
        await tenant.run(
            write_wiki,
            {"path": "projects/acme.md", "content": "# Stale", "expected_updated_at": "2020-01-01T00:00:00"},
        )
    )
    assert error_summary(stale) == _conflict("projects/acme.md", seeded["updated_at"], "nothing was written")

    vanished = tool_error(
        await tenant.run(
            write_wiki,
            {"path": "projects/gone.md", "content": "# Gone", "expected_updated_at": "2020-01-01T00:00:00"},
        )
    )
    assert error_summary(vanished) == (
        "WIKI_PAGE_NOT_FOUND",
        "Wiki page no longer exists: projects/gone.md; nothing was written. Omit expected_updated_at to create it "
        "again.",
        False,
    )

    for arguments in (
        {"path": "../x.md", "content": "x"},
        {"path": "notes.txt", "content": "x"},
        {"path": "notes/blank.md", "content": "   \n"},
    ):
        invalid = tool_error(await tenant.run(write_wiki, arguments))
        assert invalid["error_type"] == "VALIDATION_ERROR", arguments

    oversized = tool_error(
        await tenant.run(write_wiki, {"path": "notes/big.md", "content": "x" * (MAX_WIKI_PAGE_CHARS + 1)})
    )
    assert oversized["error_type"] == "ToolValidationError"

    assert await tenant.page("projects/acme.md") == before
    assert await tenant.page("projects/acme.md", owner=tenant.other_user_id) == others_before
    for path in ("projects/gone.md", "x.md", "notes.txt", "notes/blank.md", "notes/big.md"):
        assert await tenant.page(path) is None


async def test_edit_wiki_applies_exact_replacements(tenant: Tenant) -> None:
    """Fails when an edit is not applied in place, its token cannot chain a second edit, replace_all does not replace
    every occurrence and report the count, or a stale, missing, ambiguous, absent or oversized edit is not a typed
    error that leaves the page unchanged."""
    seeded = await tenant.seed_page("projects/acme.md", "# Acme\nOwner: Priya\nTODO one\nTODO two\nTODO three")

    edited = tool_result(
        await tenant.run(
            edit_wiki,
            {
                "path": "projects/acme.md",
                "old_text": "Owner: Priya",
                "new_text": "Owner: Marco",
                "expected_updated_at": _ts(seeded["updated_at"]),
            },
        )
    )
    row = await tenant.page("projects/acme.md")
    assert row is not None
    assert edited == f"Wiki page edited: projects/acme.md\nreplacements: 1\nupdated_at: {_ts(row['updated_at'])}"
    assert row["content"] == "# Acme\nOwner: Marco\nTODO one\nTODO two\nTODO three"
    chained = tool_result(
        await tenant.run(
            edit_wiki,
            {
                "path": "projects/acme.md",
                "old_text": "TODO one",
                "new_text": "Done one",
                "expected_updated_at": _updated_at(edited),
            },
        )
    )
    current = await tenant.page("projects/acme.md")
    assert current is not None
    assert chained == f"Wiki page edited: projects/acme.md\nreplacements: 1\nupdated_at: {_ts(current['updated_at'])}"
    assert current["content"] == "# Acme\nOwner: Marco\nDone one\nTODO two\nTODO three"

    def edit(
        old_text: str, new_text: str = "x", token: str | None = None, path: str = "projects/acme.md"
    ) -> dict[str, str]:
        return {
            "path": path,
            "old_text": old_text,
            "new_text": new_text,
            "expected_updated_at": token or _ts(current["updated_at"]),
        }

    stale = tool_error(await tenant.run(edit_wiki, edit("Owner: Marco", token=_ts(seeded["updated_at"]))))
    assert error_summary(stale) == _conflict("projects/acme.md", current["updated_at"], "nothing was changed")
    missing = tool_error(await tenant.run(edit_wiki, edit("x", path="projects/missing.md")))
    assert error_summary(missing) == _not_found("projects/missing.md", "nothing was changed")
    ambiguous = tool_error(await tenant.run(edit_wiki, edit("TODO")))
    assert error_summary(ambiguous) == (
        "WIKI_EDIT_TEXT_AMBIGUOUS",
        "old_text was found 2 times in projects/acme.md; nothing was changed. Include more surrounding text so it "
        "matches exactly once, or set replace_all=true to replace every occurrence.",
        False,
    )
    absent = tool_error(await tenant.run(edit_wiki, edit("Owner: Nobody")))
    assert error_summary(absent) == (
        "WIKI_EDIT_TEXT_NOT_FOUND",
        "old_text was not found in projects/acme.md; nothing was changed. Copy old_text exactly, including "
        "whitespace and line breaks.",
        False,
    )
    oversized = tool_error(await tenant.run(edit_wiki, edit("Owner: Marco", "y" * MAX_WIKI_PAGE_CHARS)))
    assert oversized["error_type"] == "VALIDATION_ERROR"
    empty = tool_error(await tenant.run(edit_wiki, edit("")))
    assert empty["error_type"] == "ToolValidationError"
    absent_all = tool_error(await tenant.run(edit_wiki, {**edit("Owner: Nobody"), "replace_all": True}))
    assert absent_all["error_type"] == "WIKI_EDIT_TEXT_NOT_FOUND"
    assert (await tenant.page("projects/acme.md"))["md5"] == current["md5"]

    replaced_all = tool_result(await tenant.run(edit_wiki, {**edit("TODO", "DONE"), "replace_all": True}))
    final = await tenant.page("projects/acme.md")
    assert final is not None
    assert (
        replaced_all == f"Wiki page edited: projects/acme.md\nreplacements: 2\nupdated_at: {_ts(final['updated_at'])}"
    )
    assert final["content"] == "# Acme\nOwner: Marco\nDone one\nDONE two\nDONE three"


async def test_move_wiki_moves_in_place_and_never_overwrites(tenant: Tenant) -> None:
    """Fails when a move changes content or created_at, leaves the source, overwrites an existing destination, or
    reports a collision, stale token, missing source or invalid destination as anything but a typed error."""
    source = await tenant.seed_page("inbox/old-name.md", "# Heronfield")
    await tenant.seed_page("projects/taken.md", "# Taken")
    destination = await tenant.page("projects/taken.md")

    collision = tool_error(
        await tenant.run(
            move_wiki,
            {
                "source_path": "inbox/old-name.md",
                "destination_path": "projects/taken.md",
                "expected_updated_at": _ts(source["updated_at"]),
            },
        )
    )
    assert error_summary(collision) == (
        "WIKI_DESTINATION_EXISTS",
        "Destination projects/taken.md already exists; nothing was moved. Choose another destination_path, or merge "
        "into it with edit_wiki or write_wiki and then delete_wiki the source.",
        False,
    )
    assert await tenant.page("projects/taken.md") == destination

    stale = tool_error(
        await tenant.run(
            move_wiki,
            {
                "source_path": "inbox/old-name.md",
                "destination_path": "projects/heronfield.md",
                "expected_updated_at": "2020-01-01T00:00:00",
            },
        )
    )
    assert error_summary(stale) == _conflict("inbox/old-name.md", source["updated_at"], "nothing was moved")
    missing = tool_error(
        await tenant.run(
            move_wiki,
            {
                "source_path": "inbox/missing.md",
                "destination_path": "projects/heronfield.md",
                "expected_updated_at": "2020-01-01T00:00:00",
            },
        )
    )
    assert error_summary(missing) == _not_found("inbox/missing.md", "nothing was moved")
    for destination_path in ("inbox/old-name.md", "projects/heronfield.txt"):
        invalid = tool_error(
            await tenant.run(
                move_wiki,
                {
                    "source_path": "inbox/old-name.md",
                    "destination_path": destination_path,
                    "expected_updated_at": _ts(source["updated_at"]),
                },
            )
        )
        assert invalid["error_type"] == "VALIDATION_ERROR", destination_path

    moved = tool_result(
        await tenant.run(
            move_wiki,
            {
                "source_path": "inbox/old-name.md",
                "destination_path": "projects/heronfield.md",
                "expected_updated_at": _ts(source["updated_at"]),
            },
        )
    )
    row = await tenant.page("projects/heronfield.md")
    assert row is not None
    assert moved == (
        "Wiki page moved: inbox/old-name.md -> projects/heronfield.md\n"
        f"created_at: {_ts(source['created_at'])}\nupdated_at: {_ts(row['updated_at'])}"
    )
    assert (row["content"], row["created_at"]) == ("# Heronfield", source["created_at"])
    assert await tenant.page("inbox/old-name.md") is None


async def test_delete_wiki_deletes_only_the_current_version(tenant: Tenant) -> None:
    """Fails when a stale or missing delete is reported on the success channel or removes a row, a malformed token
    reaches storage, or a current delete leaves the row; also fails when a wiki parameter has no schema description."""
    page = await tenant.seed_page("scratch/old-plan.md", "# Old plan")
    conversation_id = await tenant.create_conversation()

    async def delete(arguments: dict[str, Any]) -> list[Any]:
        return await tenant.run(
            delete_wiki, arguments, conversation_id=conversation_id, approval=ApprovalStatus.APPROVED
        )

    stale = tool_error(await delete({"path": "scratch/old-plan.md", "expected_updated_at": "2020-01-01T00:00:00"}))
    assert error_summary(stale) == _conflict("scratch/old-plan.md", page["updated_at"], "nothing was deleted")
    missing = tool_error(await delete({"path": "scratch/missing.md", "expected_updated_at": "2020-01-01T00:00:00"}))
    assert error_summary(missing) == _not_found("scratch/missing.md", "nothing was deleted")
    malformed = tool_error(await delete({"path": "scratch/old-plan.md", "expected_updated_at": "yesterday"}))
    assert malformed["error_type"] == "ToolValidationError"
    assert (await tenant.page("scratch/old-plan.md"))["content"] == "# Old plan"

    deleted = tool_result(await delete({"path": "scratch/old-plan.md", "expected_updated_at": _ts(page["updated_at"])}))
    assert deleted == "Wiki page deleted: scratch/old-plan.md. The user can restore it from Wiki › Trash for 30 days."
    assert await tenant.page("scratch/old-plan.md") is None

    for tool in (load_wiki, write_wiki, edit_wiki, move_wiki, delete_wiki):
        properties = tool.get().get_tool_definition()["function"]["parameters"]["properties"]
        assert all(schema.get("description") for schema in properties.values()), tool.get().name


async def test_wiki_storage_failure_and_missing_identity_are_typed(tenant: Tenant) -> None:
    """Fails when a database failure leaks driver text or reads as success, or a call without an authenticated user
    runs instead of failing with MISSING_CONTEXT."""
    await tenant.seed_page("home.md", "# Home")
    await tenant.sql("ALTER TABLE wiki_pages RENAME TO wiki_pages_unavailable")
    read = tool_error(await tenant.run(load_wiki, {}, conversation_id=None))
    listed = tool_error(await tenant.run(load_wiki, {"action": "list"}))
    searched = tool_error(await tenant.run(load_wiki, {"action": "search", "query": "Home"}))
    write = tool_error(await tenant.run(write_wiki, {"path": "notes/a.md", "content": "# A"}))
    await tenant.sql("ALTER TABLE wiki_pages_unavailable RENAME TO wiki_pages")

    assert error_summary(read) == (
        "STORAGE_UNAVAILABLE",
        "The wiki page could not be read because of a database error; do not retry in this turn.",
        False,
    )
    assert error_summary(write) == (
        "STORAGE_UNAVAILABLE",
        "The wiki page could not be saved because of a database error; do not retry in this turn.",
        False,
    )
    for error, verb in ((listed, "listed"), (searched, "searched")):
        assert error_summary(error) == (
            "STORAGE_UNAVAILABLE",
            f"The wiki pages could not be {verb} because of a database error; do not retry in this turn.",
            False,
        )
    assert "SELECT" not in json.dumps([read, write, listed, searched])

    clear_context()
    async with tenant_context(tenant.name):
        anonymous = ToolRuntimeContext(
            memory_enabled=True, memory_policy=None, execution=ToolExecutionContext(call_id="call-anonymous-wiki")
        )
        events = [event async for event in load_wiki.get().run({}, runtime=anonymous)]
    assert error_summary(tool_error(events)) == ("MISSING_CONTEXT", "load_wiki requires an authenticated user.", False)


async def test_load_wiki_reads_a_whole_page_in_one_call(tenant: Tenant) -> None:
    """Fails when a read of the largest page a user can store is sliced, capped or altered instead of returned whole,
    or a list limit is held to the search maximum."""
    line = "## 東京\n  Keep indentation.\n"
    content = line * (MAX_WIKI_PAGE_CHARS // len(line))
    page = await tenant.seed_page("notes/tokyo.md", content)

    assert tool_result(
        await tenant.run(load_wiki, {"action": "read", "path": "notes/tokyo.md"}, conversation_id=None)
    ) == (f"path: notes/tokyo.md\nupdated_at: {_ts(page['updated_at'])}\n\n{content}")
    listed = tool_result(await tenant.run(load_wiki, {"action": "list", "path": "notes", "limit": 51}))
    assert listed.splitlines()[1].startswith("- notes/tokyo.md (")


async def test_wiki_tools_without_a_verified_partition_are_missing_context(tenant: Tenant, monkeypatch) -> None:
    """Fails when, with personal scope partitioning on and no verified scope, a wiki tool reads or writes the legacy
    namespace instead of failing with MISSING_CONTEXT."""
    await tenant.seed_page("home.md", "# Home")
    monkeypatch.setattr(runtime_partition.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", True)

    read = tool_error(await tenant.run(load_wiki, {}, conversation_id=None))
    write = tool_error(await tenant.run(write_wiki, {"path": "notes/a.md", "content": "# A"}))

    for error in (read, write):
        assert error_summary(error) == (
            "MISSING_CONTEXT",
            f"{PERSONAL_SCOPE_REQUIRED_DETAIL} The wiki is unavailable in this conversation.",
            False,
        )
    assert await tenant.page("notes/a.md") is None


async def test_conversation_with_a_paged_load_wiki_call_replays_and_continues(tenant: Tenant) -> None:
    """Fails when a stored load_wiki call that used the retired start_char/max_chars arguments breaks history replay,
    or the conversation cannot continue with a whole-page read."""
    page = await tenant.seed_page("projects/acme.md", "# Acme\nRenewal closes September 30.")
    conversation_id = await tenant.create_conversation()
    root_call_id = f"{conversation_id}-root"
    call_id = f"{conversation_id}-load-wiki"
    old_arguments = {"action": "read", "path": "projects/acme.md", "start_char": 0, "max_chars": 4096}
    old_result = (
        f"path: projects/acme.md\nupdated_at: {_ts(page['updated_at'])}\nstart_char: 0\n"
        f"total_chars: {len(page['content'])}\nnext_start_char: null\n\n{page['content']}"
    )
    started_at = datetime(2026, 10, 4)
    async with tenant_context(tenant.name):
        db = await get_database()
        async with db.async_session_factory() as session:
            session.add_all(
                [
                    ConversationPart(
                        id=f"{conversation_id}-user",
                        conversation_id=conversation_id,
                        part_type="user",
                        seq=1,
                        content="When does Acme renew?",
                        started_at=started_at,
                    ),
                    ConversationPart(
                        id=f"{conversation_id}-text",
                        conversation_id=conversation_id,
                        part_type="agent_text",
                        seq=2,
                        content="Checking the wiki.",
                        call_id=root_call_id,
                        started_at=started_at,
                    ),
                    ConversationPart(
                        id=call_id,
                        conversation_id=conversation_id,
                        part_type="tool_request",
                        seq=3,
                        call_id=call_id,
                        parent_call_id=root_call_id,
                        root_call_id=root_call_id,
                        tool_name="load_wiki",
                        input_data=old_arguments,
                        status="completed",
                        started_at=started_at,
                    ),
                    ConversationPart(
                        id=f"{call_id}-response",
                        conversation_id=conversation_id,
                        part_type="tool_response",
                        seq=4,
                        call_id=call_id,
                        parent_call_id=root_call_id,
                        root_call_id=root_call_id,
                        tool_name="load_wiki",
                        output_data=tool_result_to_storage(old_result),
                        extra_metadata=tool_result_storage_metadata(old_result),
                        status="completed",
                        started_at=started_at,
                    ),
                ]
            )
            await session.execute(
                sa.update(Conversation).where(Conversation.id == conversation_id).values(append_seq=4)
            )
            await session.commit()
        async with db.async_session_factory() as session, session.begin():
            history = await history_rebuilder.rebuild_in_session(conversation_id, session)

    [replayed_call] = [call for message in history for call in message.get("tool_calls") or []]
    assert replayed_call["function"] == {"name": "load_wiki", "arguments": serialize_tool_call_arguments(old_arguments)}
    [replayed_result] = [message for message in history if message["role"] == "tool"]
    assert (replayed_result["tool_call_id"], json.loads(replayed_result["content"])) == (call_id, old_result)

    assert tool_result(
        await tenant.run(load_wiki, {"action": "read", "path": "projects/acme.md"}, conversation_id=None)
    ) == (f"path: projects/acme.md\nupdated_at: {_ts(page['updated_at'])}\n\n{page['content']}")
