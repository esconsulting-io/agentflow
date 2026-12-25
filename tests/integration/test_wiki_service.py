"""Personal wiki service contracts on real PostgreSQL: move history, cursor round-trips and partition isolation."""

from __future__ import annotations

import base64
import json
from uuid import uuid4

import pytest

from agentflow_core.execution.runtime_partition import PersonalScopePartition
from agentflow_core.wiki import (
    MAX_WIKI_CURSOR_CHARS,
    MAX_WIKI_PATH_CHARS,
    MAX_WIKI_SEARCH_QUERY_CHARS,
    WikiPageMoveCollision,
    delete_wiki_page,
    edit_wiki_page,
    get_wiki_page,
    list_wiki_tree_page,
    move_wiki_page,
    search_wiki,
    upsert_wiki_page,
)
from agentflow_core.wiki.history_service import (
    list_wiki_page_history_page,
    list_wiki_trash_page,
    restore_wiki_page_version,
)

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("processing_tenant")]

_DOWNTOWN = PersonalScopePartition("scope:v1:sha256:" + "a" * 64)
_AIRPORT = PersonalScopePartition("scope:v1:sha256:" + "b" * 64)
_LEGACY = PersonalScopePartition(None)


def _owner() -> str:
    return f"wiki-service-{uuid4().hex}"


def _reencode(cursor: str, mutate) -> str:
    padding = "=" * (-len(cursor) % 4)
    payload = json.loads(base64.urlsafe_b64decode(cursor + padding))
    mutate(payload)
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return base64.urlsafe_b64encode(encoded.encode()).decode().rstrip("=")


async def test_move_carries_the_pages_history_and_leaves_earlier_trash_at_the_source() -> None:
    """Fails when a move leaves replace/edit versions at the old path, carries an earlier page's trash entry, or
    restoring a carried version recreates the old path."""
    owner = _owner()
    earlier = await upsert_wiki_page(owner, "notes/plan.md", "earlier page", partition=_DOWNTOWN)
    await delete_wiki_page(owner, "notes/plan.md", expected_updated_at=earlier.updated_at, partition=_DOWNTOWN)
    v1 = await upsert_wiki_page(owner, "notes/plan.md", "v1", partition=_DOWNTOWN)
    v2 = await upsert_wiki_page(
        owner, "notes/plan.md", "v2 draft", expected_updated_at=v1.updated_at, partition=_DOWNTOWN, agent_id="agent-a"
    )
    v3, _ = await edit_wiki_page(
        owner, "notes/plan.md", "draft", "final", expected_updated_at=v2.updated_at, partition=_DOWNTOWN
    )

    moved = await move_wiki_page(
        owner,
        "notes/plan.md",
        "archive/plan.md",
        expected_updated_at=v3.updated_at,
        partition=_DOWNTOWN,
        agent_id="agent-mover",
    )

    assert (moved.path, moved.content, moved.created_at) == ("archive/plan.md", "v2 final", v1.created_at)
    assert moved.updated_at > v3.updated_at
    history = await list_wiki_page_history_page(owner, "archive/plan.md", limit=10, partition=_DOWNTOWN)
    assert [(entry.op, entry.agent_id) for entry in history.entries] == [("edited", None), ("replaced", "agent-a")]
    old_path_history = await list_wiki_page_history_page(owner, "notes/plan.md", limit=10, partition=_DOWNTOWN)
    assert [(entry.op, entry.path) for entry in old_path_history.entries] == [("deleted", "notes/plan.md")]

    restored = await restore_wiki_page_version(
        owner, history.entries[-1].id, expected_updated_at=moved.updated_at, partition=_DOWNTOWN
    )
    assert (restored.path, restored.content) == ("archive/plan.md", "v1")
    assert await get_wiki_page(owner, "notes/plan.md", partition=_DOWNTOWN) is None


async def test_move_never_overwrites_a_destination_or_moves_its_history() -> None:
    owner = _owner()
    source = await upsert_wiki_page(owner, "a.md", "source", partition=_DOWNTOWN)
    source = await upsert_wiki_page(
        owner, "a.md", "source v2", expected_updated_at=source.updated_at, partition=_DOWNTOWN
    )
    await upsert_wiki_page(owner, "b.md", "destination", partition=_DOWNTOWN)

    with pytest.raises(WikiPageMoveCollision):
        await move_wiki_page(
            owner, "a.md", "b.md", expected_updated_at=source.updated_at, partition=_DOWNTOWN, agent_id=None
        )

    assert (await get_wiki_page(owner, "b.md", partition=_DOWNTOWN)).content == "destination"
    source_history = await list_wiki_page_history_page(owner, "a.md", limit=10, partition=_DOWNTOWN)
    destination_history = await list_wiki_page_history_page(owner, "b.md", limit=10, partition=_DOWNTOWN)
    assert [entry.op for entry in source_history.entries] == ["replaced"]
    assert destination_history.entries == []


async def test_tree_cursor_round_trips_and_is_bound_to_its_listing() -> None:
    """Fails when paging the tree drops or repeats an entry, or a cursor is accepted for another owner, partition,
    directory, listing or in a non-canonical encoding."""
    owner = _owner()
    for directory in ("alpha", "beta"):
        await upsert_wiki_page(owner, f"projects/{directory}/notes.md", "dir", partition=_DOWNTOWN)
    for index in range(3):
        await upsert_wiki_page(owner, f"projects/page-{index}.md", "page", partition=_DOWNTOWN)

    seen: list[tuple[str, str]] = []
    cursor = None
    pages = 0
    while True:
        page = await list_wiki_tree_page(owner, directory="projects", cursor=cursor, limit=2, partition=_DOWNTOWN)
        seen.extend((entry.kind, entry.path) for entry in page.entries)
        pages += 1
        if not page.has_more:
            break
        cursor = page.next_cursor
        assert cursor is not None and len(cursor) <= MAX_WIKI_CURSOR_CHARS
    assert pages == 3
    assert seen == [
        ("directory", "projects/alpha"),
        ("directory", "projects/beta"),
        ("page", "projects/page-0.md"),
        ("page", "projects/page-1.md"),
        ("page", "projects/page-2.md"),
    ]

    first = await list_wiki_tree_page(owner, directory="projects", limit=2, partition=_DOWNTOWN)
    issued = first.next_cursor
    assert issued is not None
    tampered = _reencode(issued, lambda payload: payload["position"].update(path="elsewhere/x"))
    other_owner = _owner()
    rejected = [
        lambda: list_wiki_tree_page(other_owner, directory="projects", cursor=issued, limit=2, partition=_DOWNTOWN),
        lambda: list_wiki_tree_page(owner, directory="projects", cursor=issued, limit=2, partition=_AIRPORT),
        lambda: list_wiki_tree_page(owner, cursor=issued, limit=2, partition=_DOWNTOWN),
        lambda: search_wiki(owner, "page", directory="projects", cursor=issued, limit=2, partition=_DOWNTOWN),
        lambda: list_wiki_trash_page(owner, cursor=issued, limit=2, partition=_DOWNTOWN),
        lambda: list_wiki_tree_page(owner, directory="projects", cursor=f"{issued}==", limit=2, partition=_DOWNTOWN),
        lambda: list_wiki_tree_page(owner, directory="projects", cursor="", limit=2, partition=_DOWNTOWN),
        lambda: list_wiki_tree_page(owner, directory="projects", cursor=tampered, limit=2, partition=_DOWNTOWN),
    ]
    for call in rejected:
        with pytest.raises(ValueError, match="cursor"):
            await call()


async def test_search_cursor_round_trips_long_unicode_paths_and_is_bound_to_the_query() -> None:
    owner = _owner()
    query = "🚀" * (MAX_WIKI_SEARCH_QUERY_CHARS - 100)
    long_path = ("🚀" * (MAX_WIKI_PATH_CHARS - len(".md"))) + ".md"
    await upsert_wiki_page(owner, long_path, f"{query}\n{query}\n{query}", partition=_DOWNTOWN)

    first = await search_wiki(owner, query, limit=2, partition=_DOWNTOWN)
    assert [(match.path, match.line_number) for match in first.matches] == [(long_path, 0), (long_path, 1)]
    assert first.next_cursor is not None and len(first.next_cursor) <= MAX_WIKI_CURSOR_CHARS
    rest = await search_wiki(owner, query, cursor=first.next_cursor, limit=2, partition=_DOWNTOWN)
    assert [(match.path, match.line_number) for match in rest.matches] == [(long_path, 2), (long_path, 3)]
    assert (rest.has_more, rest.next_cursor) == (False, None)

    with pytest.raises(ValueError, match="does not match this wiki listing"):
        await search_wiki(owner, "🚀", cursor=first.next_cursor, limit=2, partition=_DOWNTOWN)
    with pytest.raises(ValueError, match="cursor must be a non-empty string"):
        await search_wiki(owner, query, cursor="", limit=2, partition=_DOWNTOWN)


async def test_history_and_trash_cursors_round_trip() -> None:
    owner = _owner()
    page = await upsert_wiki_page(owner, "log.md", "v0", partition=_DOWNTOWN)
    for index in range(1, 4):
        page = await upsert_wiki_page(
            owner, "log.md", f"v{index}", expected_updated_at=page.updated_at, partition=_DOWNTOWN
        )
    for index in range(3):
        trashed = await upsert_wiki_page(owner, f"trash-{index}.md", "gone", partition=_DOWNTOWN)
        await delete_wiki_page(owner, trashed.path, expected_updated_at=trashed.updated_at, partition=_DOWNTOWN)

    history_ids: list[str] = []
    trash_paths: list[str] = []
    cursor = None
    while True:
        history = await list_wiki_page_history_page(owner, "log.md", cursor=cursor, limit=2, partition=_DOWNTOWN)
        history_ids.extend(entry.id for entry in history.entries)
        if not history.has_more:
            break
        cursor = history.next_cursor
    cursor = None
    while True:
        trash = await list_wiki_trash_page(owner, cursor=cursor, limit=2, partition=_DOWNTOWN)
        trash_paths.extend(entry.path for entry in trash.entries)
        if not trash.has_more:
            break
        cursor = trash.next_cursor

    assert len(history_ids) == len(set(history_ids)) == 3
    assert trash_paths == ["trash-2.md", "trash-1.md", "trash-0.md"]
    first_history = await list_wiki_page_history_page(owner, "log.md", limit=2, partition=_DOWNTOWN)
    assert first_history.next_cursor is not None
    with pytest.raises(ValueError, match="does not match this wiki listing"):
        await list_wiki_page_history_page(
            owner, "other.md", cursor=first_history.next_cursor, limit=2, partition=_DOWNTOWN
        )


async def test_the_same_path_is_isolated_per_owner_and_partition() -> None:
    owner = _owner()
    for partition, content in ((_LEGACY, "legacy"), (_DOWNTOWN, "downtown"), (_AIRPORT, "airport")):
        await upsert_wiki_page(owner, "parking.md", content, partition=partition)
    await upsert_wiki_page(_owner(), "parking.md", "other owner", partition=_DOWNTOWN)

    contents = [
        (await get_wiki_page(owner, "parking.md", partition=partition)).content
        for partition in (_LEGACY, _DOWNTOWN, _AIRPORT)
    ]
    downtown_search = await search_wiki(owner, "parking", limit=10, partition=_DOWNTOWN)

    assert contents == ["legacy", "downtown", "airport"]
    assert [(match.path, match.match_type) for match in downtown_search.matches] == [("parking.md", "path")]
