from __future__ import annotations

import base64
from datetime import datetime, timedelta
import importlib
import json
from typing import Any, cast
from unittest.mock import patch

import pytest

from framework.database.base import (
    WikiDirectorySummaryData,
    WikiDirectoryTreeEntryData,
    WikiPageData,
    WikiPageDeleteStatus,
    WikiPageSummaryData,
    WikiPageTreeEntryData,
    WikiPageWriteStatus,
    WikiTreeEntryData,
)
from framework.database.migration_models import WikiPage
from framework.services.runtime_scope_policy_snapshot_service import canonical_scope_partition
from framework.wiki import wiki_service
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _dt(second: int = 0) -> datetime:
    return datetime(2026, 5, 24, 12, 0, second)


class FakeWikiDB:
    def __init__(self) -> None:
        self.pages: dict[tuple[str, str | None, str], WikiPageData] = {}
        self._clock = _dt()
        self.search_calls: list[dict[str, object]] = []

    def _next_timestamp(self) -> datetime:
        self._clock += timedelta(seconds=1)
        return self._clock

    async def get_wiki_page(
        self,
        owner_user_id: str,
        path: str,
        *,
        scope_partition_key: str | None = None,
    ) -> WikiPageData | None:
        return self.pages.get((owner_user_id, scope_partition_key, path))

    async def count_wiki_pages(self, owner_user_id: str, *, scope_partition_key: str | None = None) -> int:
        return sum(
            1
            for user_id, partition_key, _ in self.pages
            if user_id == owner_user_id and partition_key == scope_partition_key
        )

    async def list_wiki_page_summaries(
        self,
        owner_user_id: str,
        *,
        scope_partition_key: str | None = None,
        prefix: str = "",
        after_path: str | None = None,
        limit: int,
    ) -> list[WikiPageSummaryData]:
        rows = [
            WikiPageSummaryData(
                owner_user_id=page.owner_user_id,
                scope_partition_key=page.scope_partition_key,
                path=page.path,
                size_chars=len(page.content),
                created_at=page.created_at,
                updated_at=page.updated_at,
            )
            for (user_id, partition_key, path), page in self.pages.items()
            if user_id == owner_user_id
            and partition_key == scope_partition_key
            and (not prefix or path.startswith(prefix))
        ]
        rows.sort(key=lambda row: ("/" in row.path, row.path))
        if after_path is not None:
            after_key = ("/" in after_path, after_path)
            rows = [row for row in rows if ("/" in row.path, row.path) > after_key]
        return rows[:limit]

    async def list_relevant_wiki_page_summaries(
        self,
        owner_user_id: str,
        *,
        scope_partition_key: str | None = None,
        terms: list[str],
        limit: int,
    ) -> list[WikiPageSummaryData]:
        rows = await self.list_wiki_page_summaries(
            owner_user_id,
            scope_partition_key=scope_partition_key,
            limit=len(self.pages) or 1,
        )
        scored = [
            (
                sum(
                    (4 if term in row.path.lower() else 0)
                    + (1 if term in self.pages[(owner_user_id, scope_partition_key, row.path)].content.lower() else 0)
                    for term in terms
                ),
                row,
            )
            for row in rows
        ]
        scored = [(score, row) for score, row in scored if score]
        scored.sort(key=lambda item: (-item[0], -item[1].updated_at.timestamp(), item[1].path))
        return [row for _, row in scored[:limit]]

    async def list_wiki_directory_summaries(
        self,
        owner_user_id: str,
        *,
        scope_partition_key: str | None = None,
        limit: int,
    ) -> list[WikiDirectorySummaryData]:
        counts: dict[str, int] = {}
        for user_id, partition_key, path in self.pages:
            if user_id != owner_user_id or partition_key != scope_partition_key or "/" not in path:
                continue
            directory = path.split("/", 1)[0]
            counts[directory] = counts.get(directory, 0) + 1
        return [
            WikiDirectorySummaryData(name=name, page_count=page_count)
            for name, page_count in sorted(counts.items())[:limit]
        ]

    async def list_wiki_tree_entries(
        self,
        owner_user_id: str,
        *,
        scope_partition_key: str | None = None,
        prefix: str = "",
        after_kind: str | None = None,
        after_path: str | None = None,
        limit: int,
    ) -> list[WikiTreeEntryData]:
        prefix = prefix or ""
        directories: dict[str, int] = {}
        pages: list[WikiTreeEntryData] = []
        for (user_id, partition_key, path), page in self.pages.items():
            if (
                user_id != owner_user_id
                or partition_key != scope_partition_key
                or (prefix and not path.startswith(prefix))
            ):
                continue
            relative_path = path[len(prefix) :]
            if "/" in relative_path:
                child = relative_path.split("/", 1)[0]
                directories[f"{prefix}{child}"] = directories.get(f"{prefix}{child}", 0) + 1
                continue
            pages.append(
                WikiPageTreeEntryData(
                    path=path,
                    size_chars=len(page.content),
                    created_at=page.created_at,
                    updated_at=page.updated_at,
                )
            )
        entries = [
            WikiDirectoryTreeEntryData(path=path, page_count=page_count) for path, page_count in directories.items()
        ]
        entries.extend(pages)
        entries.sort(key=lambda entry: (entry.kind != "directory", entry.path))
        if after_kind is not None and after_path is not None:
            after_key = (after_kind != "directory", after_path)
            entries = [entry for entry in entries if (entry.kind != "directory", entry.path) > after_key]
        return entries[:limit]

    async def search_wiki_page_candidates(
        self,
        owner_user_id: str,
        query: str,
        *,
        scope_partition_key: str | None = None,
        prefix: str = "",
        after_path: str | None = None,
        limit: int,
    ) -> list[WikiPageData]:
        self.search_calls.append(
            {
                "owner_user_id": owner_user_id,
                "scope_partition_key": scope_partition_key,
                "query": query,
                "prefix": prefix,
                "after_path": after_path,
                "limit": limit,
            }
        )
        query_lower = query.lower()
        rows = [
            page
            for (user_id, partition_key, path), page in self.pages.items()
            if user_id == owner_user_id
            and partition_key == scope_partition_key
            and (not prefix or path.startswith(prefix))
            and (not after_path or path >= after_path)
            and (query_lower in path.lower() or query_lower in page.content.lower())
        ]
        rows.sort(key=lambda page: page.path)
        return rows[:limit]

    async def upsert_wiki_page(
        self,
        owner_user_id: str,
        path: str,
        content: str,
        *,
        scope_partition_key: str | None = None,
        expected_updated_at: datetime | None = None,
        check_cas: bool = False,
        maintenance_claim: Any | None = None,
    ) -> tuple[WikiPageWriteStatus, WikiPageData | None]:
        del maintenance_claim
        key = (owner_user_id, scope_partition_key, path)
        existing = self.pages.get(key)
        if check_cas:
            if existing is None and expected_updated_at is not None:
                return "not_found", None
            if existing is not None and expected_updated_at is None:
                return "exists", None
            if existing is not None and existing.updated_at != expected_updated_at:
                return "conflict", None
        now = self._next_timestamp()
        page = WikiPageData(
            owner_user_id=owner_user_id,
            scope_partition_key=scope_partition_key,
            path=path,
            content=content,
            created_at=existing.created_at if existing else now,
            updated_at=now,
        )
        self.pages[key] = page
        return "saved", page

    async def delete_wiki_page(
        self,
        owner_user_id: str,
        path: str,
        *,
        scope_partition_key: str | None = None,
        expected_updated_at: datetime,
    ) -> WikiPageDeleteStatus:
        key = (owner_user_id, scope_partition_key, path)
        existing = self.pages.get(key)
        if existing is None:
            return "not_found"
        if existing.updated_at != expected_updated_at:
            return "conflict"
        del self.pages[key]
        return "deleted"

    async def move_wiki_page(
        self,
        owner_user_id: str,
        source_path: str,
        destination_path: str,
        *,
        scope_partition_key: str | None = None,
        expected_updated_at: datetime,
    ) -> tuple[str, WikiPageData | None]:
        source_key = (owner_user_id, scope_partition_key, source_path)
        destination_key = (owner_user_id, scope_partition_key, destination_path)
        source = self.pages.get(source_key)
        if source is None:
            return "not_found", None
        if destination_key in self.pages:
            return "collision", None
        if source.updated_at != expected_updated_at:
            return "conflict", None
        moved = WikiPageData(
            owner_user_id=owner_user_id,
            scope_partition_key=scope_partition_key,
            path=destination_path,
            content=source.content,
            created_at=source.created_at,
            updated_at=self._next_timestamp(),
        )
        del self.pages[source_key]
        self.pages[destination_key] = moved
        return "moved", moved


@pytest.fixture
def fake_db() -> FakeWikiDB:
    return FakeWikiDB()


@pytest.mark.parametrize(
    "path",
    [
        "/home.md",
        "../home.md",
        "projects/../home.md",
        "projects/.secret/home.md",
        ".hidden/home.md",
        "projects//home.md",
        "projects/home.txt",
        " projects/home.md",
        "projects/home.md ",
        "projects\\home.md",
        "projects/ac me.md",
        "projects/acme.md/notes.md",
        "projects/acme\x00.md",
    ],
)
async def test_validate_wiki_page_path_rejects_unsafe_paths(path: str) -> None:
    with pytest.raises(ValueError):
        wiki_service.validate_wiki_page_path(path)


async def test_validate_wiki_page_path_accepts_nested_markdown() -> None:
    assert wiki_service.validate_wiki_page_path("projects/acme/notes.md") == "projects/acme/notes.md"


async def test_validate_wiki_directory_prefix_rejects_invalid_paths() -> None:
    with pytest.raises(ValueError):
        wiki_service.validate_wiki_directory_prefix("projects/../notes")
    with pytest.raises(ValueError):
        wiki_service.validate_wiki_directory_prefix("projects/.private")
    with pytest.raises(ValueError):
        wiki_service.validate_wiki_directory_prefix("projects/acme.md")
    with pytest.raises(ValueError):
        wiki_service.validate_wiki_directory_prefix("/")
    with pytest.raises(ValueError):
        wiki_service.validate_wiki_directory_prefix("projects//")
    with pytest.raises(ValueError, match="cannot end"):
        wiki_service.validate_wiki_directory_prefix("projects/")
    with pytest.raises(ValueError, match="cannot be empty"):
        wiki_service.validate_wiki_directory_prefix("")


async def test_validate_wiki_directory_prefix_accepts_nested_directory() -> None:
    assert wiki_service.validate_wiki_directory_prefix("projects/acme") == "projects/acme/"
    assert wiki_service.validate_wiki_directory_prefix(None) == ""


async def test_validate_wiki_search_limit_rejects_over_max() -> None:
    with pytest.raises(ValueError, match="cannot exceed"):
        wiki_service.validate_wiki_search_limit(wiki_service.MAX_WIKI_SEARCH_MATCHES + 1)


async def test_wiki_tree_cursor_enumerates_more_than_tool_page_limit(fake_db: FakeWikiDB) -> None:
    with patch.object(wiki_service, "get_database", return_value=fake_db):
        for index in range(75):
            await wiki_service.upsert_wiki_page("u1", f"page-{index:03}.md", f"# Page {index}")

        first = await wiki_service.list_wiki_tree_page("u1", limit=50)
        second = await wiki_service.list_wiki_tree_page("u1", cursor=first.next_cursor, limit=50)

    assert len(first.entries) == 50
    assert first.has_more is True
    assert first.next_cursor is not None
    assert len(second.entries) == 25
    assert second.has_more is False
    assert second.next_cursor is None
    assert [entry.path for entry in first.entries + second.entries] == [f"page-{index:03}.md" for index in range(75)]


async def test_wiki_page_summary_cursor_enumerates_more_than_rest_page_limit(fake_db: FakeWikiDB) -> None:
    with patch.object(wiki_service, "get_database", return_value=fake_db):
        for index in range(225):
            await wiki_service.upsert_wiki_page("u1", f"page-{index:03}.md", f"# Page {index}")

        first = await wiki_service.list_wiki_page_summary_page("u1", limit=200)
        second = await wiki_service.list_wiki_page_summary_page("u1", cursor=first.next_cursor, limit=200)

    assert len(first.entries) == 200
    assert first.has_more is True
    assert len(second.entries) == 25
    assert second.has_more is False
    assert [entry.path for entry in first.entries + second.entries] == [f"page-{index:03}.md" for index in range(225)]


async def test_wiki_tree_cursor_is_stable_when_entries_are_inserted_between_pages(fake_db: FakeWikiDB) -> None:
    with patch.object(wiki_service, "get_database", return_value=fake_db):
        for path in ("b.md", "d.md", "f.md"):
            await wiki_service.upsert_wiki_page("u1", path, f"# {path}")

        first = await wiki_service.list_wiki_tree_page("u1", limit=2)
        await wiki_service.upsert_wiki_page("u1", "a.md", "# Before cursor")
        await wiki_service.upsert_wiki_page("u1", "e.md", "# After cursor")
        second = await wiki_service.list_wiki_tree_page("u1", cursor=first.next_cursor, limit=10)

    assert [entry.path for entry in first.entries] == ["b.md", "d.md"]
    assert [entry.path for entry in second.entries] == ["e.md", "f.md"]


async def test_wiki_tree_cursor_rejects_a_different_directory(fake_db: FakeWikiDB) -> None:
    with patch.object(wiki_service, "get_database", return_value=fake_db):
        await wiki_service.upsert_wiki_page("u1", "projects/a.md", "# A")
        await wiki_service.upsert_wiki_page("u1", "projects/b.md", "# B")
        first = await wiki_service.list_wiki_tree_page("u1", directory="projects", limit=1)

        with pytest.raises(ValueError, match="outside the requested directory"):
            await wiki_service.list_wiki_tree_page("u1", directory="topics", cursor=first.next_cursor, limit=1)


async def test_wiki_curation_relevance_finds_page_beyond_alphabetic_first_40(fake_db: FakeWikiDB) -> None:
    with patch.object(wiki_service, "get_database", return_value=fake_db):
        for index in range(50):
            await wiki_service.upsert_wiki_page("u1", f"archive/page-{index:02}.md", "# Archived topic")
        await wiki_service.upsert_wiki_page(
            "u1",
            "projects/zeta-launch.md",
            "# Zeta launch\n\nThe launch policy requires a security review.",
        )

        pages = await wiki_service.list_relevant_wiki_page_summaries(
            "u1",
            "We decided the Zeta launch policy requires security approval.",
            limit=40,
        )

    assert pages[0].path == "projects/zeta-launch.md"
    assert all(page.path != "archive/page-00.md" for page in pages)


async def test_wiki_curation_relevance_returns_no_arbitrary_pages_without_query_terms(fake_db: FakeWikiDB) -> None:
    with patch.object(wiki_service, "get_database", return_value=fake_db):
        await wiki_service.upsert_wiki_page("u1", "alpha.md", "# Alpha")
        await wiki_service.upsert_wiki_page("u1", "beta.md", "# Beta")
        await wiki_service.upsert_wiki_page("u1", "gamma.md", "# Gamma")

        pages = await wiki_service.list_relevant_wiki_page_summaries("u1", "--- !!!", limit=2)

    assert pages == []


async def test_wiki_curation_relevance_supports_non_english_terms_without_fallback(fake_db: FakeWikiDB) -> None:
    with patch.object(wiki_service, "get_database", return_value=fake_db):
        await wiki_service.upsert_wiki_page("u1", "archive/unrelated.md", "# Unrelated")
        await wiki_service.upsert_wiki_page("u1", "projects/release.md", "# 发布流程\n\n需要安全审批。")

        pages = await wiki_service.list_relevant_wiki_page_summaries(
            "u1",
            "发布流程，发布流程已经确定。",
            limit=2,
        )

    assert [page.path for page in pages] == ["projects/release.md"]


async def test_validate_wiki_page_content_rejects_blank() -> None:
    with pytest.raises(ValueError, match="content is required"):
        wiki_service.validate_wiki_page_content("")
    with pytest.raises(ValueError, match="content is required"):
        wiki_service.validate_wiki_page_content(" \n ")
    with pytest.raises(ValueError, match="NUL"):
        wiki_service.validate_wiki_page_content("content\x00")


async def test_wiki_model_and_migration_shape() -> None:
    migration = importlib.import_module("migrations.versions.0243_personal_wiki_scope_partition")
    assert migration.down_revision == "0242_memory_embedding_provenance"
    assert WikiPage.__tablename__ == "wiki_pages"
    assert {column.name for column in WikiPage.__table__.primary_key.columns} == {
        "owner_user_id",
        "scope_partition_key",
        "path",
    }
    assert set(WikiPage.__table__.columns.keys()) == {
        "owner_user_id",
        "scope_partition_key",
        "path",
        "content",
        "created_at",
        "updated_at",
    }
    assert "idx_wiki_pages_owner_updated" not in {index.name for index in WikiPage.__table__.indexes}


async def test_personal_wiki_runtime_uses_the_signed_session_partition(fake_db: FakeWikiDB) -> None:
    owner_user_id = RealTestDataFactory.create_unique_id("wiki-gate-owner")
    partition = "scope:v1:sha256:" + "a" * 64
    with (
        patch.object(wiki_service, "get_database", return_value=fake_db),
        patch.object(wiki_service, "current_runtime_scope_partition", return_value=partition),
    ):
        saved = await wiki_service.upsert_wiki_page(owner_user_id, "parking.md", "legacy marker")

    assert saved.scope_partition_key == partition
    assert await fake_db.get_wiki_page(owner_user_id, "parking.md", scope_partition_key=partition) == saved


async def test_unpartitioned_runtime_preserves_existing_cursor_contracts(
    fake_db: FakeWikiDB,
) -> None:
    owner_user_id = RealTestDataFactory.create_unique_id("wiki-cursor-compat-owner")
    with patch.object(wiki_service, "get_database", return_value=fake_db):
        await wiki_service.upsert_wiki_page(owner_user_id, "a.md", "needle one")
        await wiki_service.upsert_wiki_page(owner_user_id, "b.md", "needle two")
        await wiki_service.upsert_wiki_page(owner_user_id, "projects/a.md", "tree one")
        await wiki_service.upsert_wiki_page(owner_user_id, "topics/a.md", "tree two")

        list_page = await wiki_service.list_wiki_page_summary_page(owner_user_id, limit=1)
        tree_page = await wiki_service.list_wiki_tree_page(owner_user_id, limit=1)
        search_page = await wiki_service.search_wiki(owner_user_id, "needle", limit=1)

        list_continuation = await wiki_service.list_wiki_page_summary_page(
            owner_user_id,
            cursor=list_page.next_cursor,
            limit=1,
        )
        tree_continuation = await wiki_service.list_wiki_tree_page(
            owner_user_id,
            cursor=tree_page.next_cursor,
            limit=1,
        )
        search_continuation = await wiki_service.search_wiki(
            owner_user_id,
            "needle",
            cursor=search_page.next_cursor,
            limit=1,
        )

    assert list_continuation.entries
    assert tree_continuation.entries
    assert search_continuation.matches
    for cursor in (list_page.next_cursor, tree_page.next_cursor, search_page.next_cursor):
        assert cursor is not None
        payload = json.loads(base64.urlsafe_b64decode(cursor + ("=" * (-len(cursor) % 4))))
        assert payload["version" if "version" in payload else "v"] == 1


async def test_same_owner_wiki_paths_are_exactly_partitioned_without_legacy_fallback(fake_db: FakeWikiDB) -> None:
    owner_user_id = RealTestDataFactory.create_unique_id("wiki-partition-owner")
    tenant_id = RealTestDataFactory.create_unique_id("wiki-tenant")
    downtown_partition = canonical_scope_partition(
        tenant_id,
        [
            {
                "provider": "xas",
                "scopeType": "location",
                "scopeId": RealTestDataFactory.create_unique_id("downtown"),
            }
        ],
    )
    airport_partition = canonical_scope_partition(
        tenant_id,
        [
            {
                "provider": "xas",
                "scopeType": "location",
                "scopeId": RealTestDataFactory.create_unique_id("airport"),
            }
        ],
    )

    with patch.object(wiki_service, "get_database", return_value=fake_db):
        with patch.object(wiki_service, "active_wiki_scope_partition", return_value=None):
            legacy = await wiki_service.upsert_wiki_page(owner_user_id, "legacy.md", "legacy-only marker")
        with patch.object(wiki_service, "active_wiki_scope_partition", return_value=downtown_partition):
            downtown = await wiki_service.upsert_wiki_page(owner_user_id, "parking.md", "downtown marker")
            assert await wiki_service.get_wiki_page(owner_user_id, "legacy.md") is None
        with patch.object(wiki_service, "active_wiki_scope_partition", return_value=airport_partition):
            airport = await wiki_service.upsert_wiki_page(owner_user_id, "parking.md", "airport marker")
            assert await wiki_service.get_wiki_page(owner_user_id, "legacy.md") is None

            airport_search = await wiki_service.search_wiki(owner_user_id, "marker")
            with pytest.raises(wiki_service.WikiPageNotFound):
                await wiki_service.delete_wiki_page(
                    owner_user_id,
                    "legacy.md",
                    expected_updated_at=legacy.updated_at,
                )

        with patch.object(wiki_service, "active_wiki_scope_partition", return_value=downtown_partition):
            downtown_search = await wiki_service.search_wiki(owner_user_id, "marker")
            loaded_downtown = await wiki_service.get_wiki_page(owner_user_id, "parking.md")
        with patch.object(wiki_service, "active_wiki_scope_partition", return_value=airport_partition):
            loaded_airport = await wiki_service.get_wiki_page(owner_user_id, "parking.md")

    assert downtown.scope_partition_key == downtown_partition
    assert airport.scope_partition_key == airport_partition
    assert loaded_downtown is not None and loaded_downtown.content == "downtown marker"
    assert loaded_airport is not None and loaded_airport.content == "airport marker"
    assert [match.snippet for match in downtown_search.matches] == ["downtown marker"]
    assert [match.snippet for match in airport_search.matches] == ["airport marker"]


async def test_explicit_partition_keeps_background_curation_out_of_runtime_ambient_scope(fake_db: FakeWikiDB) -> None:
    owner_user_id = RealTestDataFactory.create_unique_id("wiki-curator-owner")
    partition = "scope:v1:sha256:" + "c" * 64
    explicit_partition = wiki_service.WikiScopePartition(partition)

    with (
        patch.object(wiki_service, "get_database", return_value=fake_db),
        patch.object(wiki_service, "active_wiki_scope_partition", return_value=None),
    ):
        created = await wiki_service.upsert_wiki_page(
            owner_user_id,
            "parking.md",
            "downtown parking marker",
            partition=explicit_partition,
        )
        loaded = await wiki_service.get_wiki_page(
            owner_user_id,
            "parking.md",
            partition=explicit_partition,
        )
        relevant = await wiki_service.list_relevant_wiki_page_summaries(
            owner_user_id,
            "downtown parking",
            limit=5,
            partition=explicit_partition,
        )
        edited = await wiki_service.edit_wiki_page(
            owner_user_id,
            "parking.md",
            "downtown",
            "airport",
            expected_updated_at=created.updated_at,
            partition=explicit_partition,
        )
        assert await wiki_service.get_wiki_page(owner_user_id, "parking.md") is None

    assert loaded == created
    assert [page.path for page in relevant] == ["parking.md"]
    assert edited.scope_partition_key == partition
    assert edited.content == "airport parking marker"


async def test_explicit_legacy_partition_does_not_follow_active_runtime_scope(fake_db: FakeWikiDB) -> None:
    owner_user_id = RealTestDataFactory.create_unique_id("wiki-legacy-curator-owner")
    runtime_partition = "scope:v1:sha256:" + "d" * 64

    with (
        patch.object(wiki_service, "get_database", return_value=fake_db),
        patch.object(wiki_service, "active_wiki_scope_partition", return_value=runtime_partition),
    ):
        legacy = await wiki_service.upsert_wiki_page(
            owner_user_id,
            "legacy.md",
            "legacy quarantine marker",
            partition=wiki_service.WikiScopePartition(None),
        )
        assert await wiki_service.get_wiki_page(owner_user_id, "legacy.md") is None
        assert (
            await wiki_service.get_wiki_page(
                owner_user_id,
                "legacy.md",
                partition=wiki_service.WikiScopePartition(None),
            )
            == legacy
        )


async def test_upsert_creates_then_requires_cas_for_overwrite(fake_db: FakeWikiDB) -> None:
    with (
        patch.object(wiki_service, "get_database", return_value=fake_db),
        patch.object(wiki_service, "_invalidate_prompt_cache") as mock_invalidate,
    ):
        created = await wiki_service.upsert_wiki_page("u1", "home.md", "# Home")
        with pytest.raises(wiki_service.WikiPageConflict):
            await wiki_service.upsert_wiki_page("u1", "home.md", "# Overwrite")
        updated = await wiki_service.upsert_wiki_page(
            "u1",
            "home.md",
            "# Updated",
            expected_updated_at=created.updated_at,
        )

    assert updated.content == "# Updated"
    assert updated.updated_at > created.updated_at
    assert mock_invalidate.call_count == 2
    mock_invalidate.assert_called_with("u1")


async def test_upsert_rejects_stale_expected_updated_at(fake_db: FakeWikiDB) -> None:
    with patch.object(wiki_service, "get_database", return_value=fake_db):
        created = await wiki_service.upsert_wiki_page("u1", "home.md", "# Home")
        await wiki_service.upsert_wiki_page("u1", "home.md", "# New", expected_updated_at=created.updated_at)
        with pytest.raises(wiki_service.WikiPageConflict):
            await wiki_service.upsert_wiki_page("u1", "home.md", "# Stale", expected_updated_at=created.updated_at)


async def test_upsert_distinguishes_concurrent_deletion_from_stale_update(fake_db: FakeWikiDB) -> None:
    with patch.object(wiki_service, "get_database", return_value=fake_db):
        created = await wiki_service.upsert_wiki_page("u1", "home.md", "# Home")
        del fake_db.pages[("u1", None, "home.md")]

        with pytest.raises(wiki_service.WikiPageNotFound):
            await wiki_service.upsert_wiki_page(
                "u1",
                "home.md",
                "# Draft",
                expected_updated_at=created.updated_at,
            )


async def test_edit_replaces_exact_text_with_cas(fake_db: FakeWikiDB) -> None:
    with patch.object(wiki_service, "get_database", return_value=fake_db):
        created = await wiki_service.upsert_wiki_page("u1", "projects/acme.md", "Alpha\nBeta\nGamma")
        edited = await wiki_service.edit_wiki_page(
            "u1",
            "projects/acme.md",
            "Beta",
            "Decision: ship",
            expected_updated_at=created.updated_at,
        )

    assert edited.content == "Alpha\nDecision: ship\nGamma"


async def test_edit_rejects_missing_and_ambiguous_old_text(fake_db: FakeWikiDB) -> None:
    with patch.object(wiki_service, "get_database", return_value=fake_db):
        created = await wiki_service.upsert_wiki_page("u1", "home.md", "repeat\nrepeat")
        with pytest.raises(ValueError, match="not found"):
            await wiki_service.edit_wiki_page(
                "u1",
                "home.md",
                "missing",
                "x",
                expected_updated_at=created.updated_at,
            )
        with pytest.raises(wiki_service.WikiEditTextAmbiguous, match="appears 2 times"):
            await wiki_service.edit_wiki_page(
                "u1",
                "home.md",
                "repeat",
                "x",
                expected_updated_at=created.updated_at,
            )


async def test_move_wiki_page_preserves_page_and_advances_cas(fake_db: FakeWikiDB) -> None:
    with (
        patch.object(wiki_service, "get_database", return_value=fake_db),
        patch.object(wiki_service, "_invalidate_prompt_cache") as mock_invalidate,
    ):
        created = await wiki_service.upsert_wiki_page("u1", "projects/acme.md", "# Acme")
        moved = await wiki_service.move_wiki_page(
            "u1",
            "projects/acme.md",
            "archive/acme.md",
            expected_updated_at=created.updated_at,
        )

    assert moved.path == "archive/acme.md"
    assert moved.content == created.content
    assert moved.created_at == created.created_at
    assert moved.updated_at > created.updated_at
    assert await fake_db.get_wiki_page("u1", "projects/acme.md") is None
    assert await fake_db.get_wiki_page("u1", "archive/acme.md") == moved
    assert mock_invalidate.call_count == 2


async def test_move_wiki_page_rejects_collision_and_stale_source(fake_db: FakeWikiDB) -> None:
    with patch.object(wiki_service, "get_database", return_value=fake_db):
        source = await wiki_service.upsert_wiki_page("u1", "source.md", "# Source")
        await wiki_service.upsert_wiki_page("u1", "destination.md", "# Destination")
        with pytest.raises(wiki_service.WikiPageMoveCollision, match="already exists"):
            await wiki_service.move_wiki_page(
                "u1",
                "source.md",
                "destination.md",
                expected_updated_at=source.updated_at,
            )

        current = await wiki_service.upsert_wiki_page(
            "u1", "source.md", "# Current", expected_updated_at=source.updated_at
        )
        with pytest.raises(wiki_service.WikiPageConflict, match="changed after it was read") as conflict:
            await wiki_service.move_wiki_page(
                "u1",
                "source.md",
                "available.md",
                expected_updated_at=source.updated_at,
            )
        assert conflict.value.current_updated_at == current.updated_at

    assert (await fake_db.get_wiki_page("u1", "source.md")).updated_at == current.updated_at
    assert (await fake_db.get_wiki_page("u1", "destination.md")).content == "# Destination"


async def test_move_wiki_page_is_owner_scoped_and_rejects_invalid_destination(fake_db: FakeWikiDB) -> None:
    with patch.object(wiki_service, "get_database", return_value=fake_db):
        source = await wiki_service.upsert_wiki_page("u1", "source.md", "# U1")
        other_user_page = await wiki_service.upsert_wiki_page("u2", "archive/source.md", "# U2")
        moved = await wiki_service.move_wiki_page(
            "u1",
            "source.md",
            "archive/source.md",
            expected_updated_at=source.updated_at,
        )

        with pytest.raises(ValueError, match="must end with .md"):
            await wiki_service.move_wiki_page(
                "u1",
                "archive/source.md",
                "archive/source.txt",
                expected_updated_at=moved.updated_at,
            )
        with pytest.raises(ValueError, match="must differ"):
            await wiki_service.move_wiki_page(
                "u1",
                "archive/source.md",
                "archive/source.md",
                expected_updated_at=moved.updated_at,
            )

    assert (await fake_db.get_wiki_page("u1", "archive/source.md")).content == "# U1"
    assert await fake_db.get_wiki_page("u2", "archive/source.md") == other_user_page


async def test_move_wiki_page_rejects_maximum_cas_before_database_access(fake_db: FakeWikiDB) -> None:
    with (
        patch.object(wiki_service, "get_database", return_value=fake_db),
        pytest.raises(ValueError, match="earlier than the maximum"),
    ):
        await wiki_service.move_wiki_page(
            "u1",
            "source.md",
            "archive/source.md",
            expected_updated_at=datetime.max,
        )


async def test_delete_wiki_page_requires_cas_and_invalidates_cache(fake_db: FakeWikiDB) -> None:
    with (
        patch.object(wiki_service, "get_database", return_value=fake_db),
        patch.object(wiki_service, "_invalidate_prompt_cache") as mock_invalidate,
    ):
        created = await wiki_service.upsert_wiki_page("u1", "home.md", "# Home")
        await wiki_service.delete_wiki_page("u1", "home.md", expected_updated_at=created.updated_at)

    assert await fake_db.get_wiki_page("u1", "home.md") is None
    assert mock_invalidate.call_count == 2


async def test_delete_wiki_page_rejects_missing_and_stale_pages(fake_db: FakeWikiDB) -> None:
    with patch.object(wiki_service, "get_database", return_value=fake_db):
        created = await wiki_service.upsert_wiki_page("u1", "home.md", "# Home")
        await wiki_service.upsert_wiki_page("u1", "home.md", "# New", expected_updated_at=created.updated_at)
        with pytest.raises(wiki_service.WikiPageConflict):
            await wiki_service.delete_wiki_page("u1", "home.md", expected_updated_at=created.updated_at)
        with pytest.raises(wiki_service.WikiPageNotFound):
            await wiki_service.delete_wiki_page("u1", "missing.md", expected_updated_at=created.updated_at)


async def test_search_wiki_matches_paths_and_content_with_bounds(fake_db: FakeWikiDB) -> None:
    long_line = "needle " + ("x" * 500)
    with patch.object(wiki_service, "get_database", return_value=fake_db):
        await wiki_service.upsert_wiki_page("u1", "projects/needle.md", "No content hit")
        await wiki_service.upsert_wiki_page("u1", "topics/search.md", f"First\n  needle indented\n{long_line}")
        search_page = await wiki_service.search_wiki("u1", "needle", limit=5)

    rendered = [match.render() for match in search_page.matches]
    assert rendered[0] == "projects/needle.md:0: projects/needle.md"
    assert rendered[1] == "topics/search.md:2:   needle indented"
    assert rendered[2].startswith("topics/search.md:3: needle ")
    assert len(rendered[2]) < 360
    assert [match.match_type for match in search_page.matches] == ["path", "content", "content"]
    assert search_page.next_cursor is None
    assert search_page.has_more is False


async def test_search_wiki_passes_prefix_and_limit_to_database(fake_db: FakeWikiDB) -> None:
    with patch.object(wiki_service, "get_database", return_value=fake_db):
        await wiki_service.upsert_wiki_page("u1", "projects/acme.md", "needle")
        await wiki_service.upsert_wiki_page("u1", "topics/acme.md", "needle")
        search_page = await wiki_service.search_wiki("u1", "needle", directory="projects", limit=1)

    assert [match.path for match in search_page.matches] == ["projects/acme.md"]
    assert fake_db.search_calls[-1] == {
        "owner_user_id": "u1",
        "scope_partition_key": None,
        "query": "needle",
        "prefix": "projects/",
        "after_path": None,
        "limit": 3,
    }


async def test_search_wiki_paginates_without_duplicates(fake_db: FakeWikiDB) -> None:
    with patch.object(wiki_service, "get_database", return_value=fake_db):
        await wiki_service.upsert_wiki_page("u1", "a.md", "needle one\nneedle two")
        await wiki_service.upsert_wiki_page("u1", "b-needle.md", "needle three")

        first_page = await wiki_service.search_wiki("u1", "needle", limit=2)
        second_page = await wiki_service.search_wiki("u1", "needle", limit=2, cursor=first_page.next_cursor)

    assert [(match.path, match.line_number) for match in first_page.matches] == [("a.md", 1), ("a.md", 2)]
    assert first_page.has_more is True
    assert first_page.next_cursor is not None
    assert [(match.path, match.line_number) for match in second_page.matches] == [
        ("b-needle.md", 0),
        ("b-needle.md", 1),
    ]
    assert second_page.has_more is False
    assert second_page.next_cursor is None
    assert fake_db.search_calls[-1]["after_path"] == "a.md"


async def test_search_wiki_continues_within_cursor_page_without_drops_or_repeats(fake_db: FakeWikiDB) -> None:
    with patch.object(wiki_service, "get_database", return_value=fake_db):
        await wiki_service.upsert_wiki_page(
            "u1",
            "a.md",
            "needle one\nneedle two\nneedle three\nneedle four",
        )

        first_page = await wiki_service.search_wiki("u1", "needle", limit=2)
        second_page = await wiki_service.search_wiki("u1", "needle", limit=2, cursor=first_page.next_cursor)

    assert [(match.path, match.line_number) for match in first_page.matches] == [("a.md", 1), ("a.md", 2)]
    assert [(match.path, match.line_number) for match in second_page.matches] == [("a.md", 3), ("a.md", 4)]
    assert first_page.has_more is True
    assert second_page.has_more is False


async def test_search_contract_rejects_duplicate_coordinates_and_impossible_pagination() -> None:
    duplicate = wiki_service.WikiSearchMatch(
        path="home.md",
        line_number=1,
        snippet="needle",
        match_type="content",
    )
    with pytest.raises(ValueError, match="unique"):
        wiki_service.WikiSearchPage(matches=[duplicate, duplicate], next_cursor=None, has_more=False)
    with pytest.raises(ValueError, match="non-empty"):
        wiki_service.WikiSearchPage(matches=[], next_cursor=None, has_more=True)
    with pytest.raises(ValueError, match="must be null"):
        wiki_service.WikiSearchPage(matches=[], next_cursor="cursor", has_more=False)


async def test_search_match_contract_rejects_invalid_coordinates() -> None:
    with pytest.raises(ValueError, match="line_number 0"):
        wiki_service.WikiSearchMatch(path="home.md", line_number=1, snippet="home.md", match_type="path")
    with pytest.raises(ValueError, match="positive"):
        wiki_service.WikiSearchMatch(path="home.md", line_number=0, snippet="needle", match_type="content")
    with pytest.raises(ValueError, match="must end with .md"):
        wiki_service.WikiSearchMatch(path="home.txt", line_number=1, snippet="needle", match_type="content")


async def test_search_wiki_cursor_is_bound_to_search(fake_db: FakeWikiDB) -> None:
    with patch.object(wiki_service, "get_database", return_value=fake_db):
        await wiki_service.upsert_wiki_page("u1", "a.md", "needle one\nneedle two")
        first_page = await wiki_service.search_wiki("u1", "needle", limit=1)

        with pytest.raises(ValueError, match="does not match"):
            await wiki_service.search_wiki("u1", "other", limit=1, cursor=first_page.next_cursor)
        with pytest.raises(ValueError, match="invalid"):
            await wiki_service.search_wiki("u1", "needle", limit=1, cursor="not-a-canonical-cursor")


async def test_search_wiki_cursor_is_bound_to_owner(fake_db: FakeWikiDB) -> None:
    with patch.object(wiki_service, "get_database", return_value=fake_db):
        await wiki_service.upsert_wiki_page("u1", "a.md", "needle one\nneedle two")
        await wiki_service.upsert_wiki_page("u2", "z.md", "needle three")
        first_page = await wiki_service.search_wiki("u1", "needle", limit=1)

        with pytest.raises(ValueError, match="does not match"):
            await wiki_service.search_wiki("u2", "needle", limit=1, cursor=first_page.next_cursor)


async def test_wiki_cursors_are_bound_to_the_exact_runtime_partition(fake_db: FakeWikiDB) -> None:
    owner_user_id = RealTestDataFactory.create_unique_id("wiki-cursor-owner")
    tenant_id = RealTestDataFactory.create_unique_id("wiki-cursor-tenant")
    downtown_partition = canonical_scope_partition(
        tenant_id,
        [
            {
                "provider": "xas",
                "scopeType": "location",
                "scopeId": RealTestDataFactory.create_unique_id("cursor-downtown"),
            }
        ],
    )
    airport_partition = canonical_scope_partition(
        tenant_id,
        [
            {
                "provider": "xas",
                "scopeType": "location",
                "scopeId": RealTestDataFactory.create_unique_id("cursor-airport"),
            }
        ],
    )
    with patch.object(wiki_service, "get_database", return_value=fake_db):
        with patch.object(wiki_service, "active_wiki_scope_partition", return_value=downtown_partition):
            await wiki_service.upsert_wiki_page(owner_user_id, "a.md", "needle one")
            await wiki_service.upsert_wiki_page(owner_user_id, "b.md", "needle two")
            await wiki_service.upsert_wiki_page(owner_user_id, "projects/a.md", "tree one")
            await wiki_service.upsert_wiki_page(owner_user_id, "topics/a.md", "tree two")
            list_page = await wiki_service.list_wiki_page_summary_page(owner_user_id, limit=1)
            tree_page = await wiki_service.list_wiki_tree_page(owner_user_id, limit=1)
            tree_continuation = await wiki_service.list_wiki_tree_page(
                owner_user_id,
                cursor=tree_page.next_cursor,
                limit=1,
            )
            search_page = await wiki_service.search_wiki(owner_user_id, "needle", limit=1)

        assert tree_continuation.entries

        with patch.object(wiki_service, "active_wiki_scope_partition", return_value=airport_partition):
            with pytest.raises(ValueError, match="current wiki partition"):
                await wiki_service.list_wiki_page_summary_page(
                    owner_user_id,
                    cursor=list_page.next_cursor,
                    limit=1,
                )
            with pytest.raises(ValueError, match="current wiki partition"):
                await wiki_service.list_wiki_tree_page(
                    owner_user_id,
                    cursor=tree_page.next_cursor,
                    limit=1,
                )
            with pytest.raises(ValueError, match="current search"):
                await wiki_service.search_wiki(
                    owner_user_id,
                    "needle",
                    cursor=search_page.next_cursor,
                    limit=1,
                )


async def test_search_wiki_cursor_rejects_boolean_version(fake_db: FakeWikiDB) -> None:
    malformed_cursor = (
        base64.urlsafe_b64encode(
            json.dumps(
                {
                    "v": True,
                    "scope": wiki_service._search_cursor_scope("u1", "needle", ""),
                    "path": "a.md",
                    "line_number": 1,
                },
                separators=(",", ":"),
            ).encode("utf-8")
        )
        .decode("ascii")
        .rstrip("=")
    )

    with (
        patch.object(wiki_service, "get_database", return_value=fake_db),
        pytest.raises(ValueError, match="invalid"),
    ):
        await wiki_service.search_wiki("u1", "needle", limit=1, cursor=malformed_cursor)


async def test_search_wiki_cursor_bounds_cover_valid_unicode_inputs() -> None:
    query = "🚀" * wiki_service.MAX_WIKI_SEARCH_QUERY_CHARS
    path = ("🚀" * (wiki_service.MAX_WIKI_PATH_CHARS - len(".md"))) + ".md"
    encoded = wiki_service._encode_search_cursor(
        wiki_service._WikiSearchCursor(
            scope=wiki_service._search_cursor_scope("u1", query, ""),
            path=path,
            line_number=1,
        )
    )

    assert len(encoded) <= wiki_service.MAX_WIKI_SEARCH_CURSOR_CHARS
    assert wiki_service._decode_search_cursor(encoded, user_id="u1", query=query, directory_prefix="").path == path


async def test_search_wiki_isolates_results_by_owner(fake_db: FakeWikiDB) -> None:
    with patch.object(wiki_service, "get_database", return_value=fake_db):
        await wiki_service.upsert_wiki_page("u1", "mine.md", "needle one")
        await wiki_service.upsert_wiki_page("u2", "secret.md", "needle two")
        search_page = await wiki_service.search_wiki("u1", "needle")

    assert [match.path for match in search_page.matches] == ["mine.md"]


async def test_search_wiki_rejects_multiline_query(fake_db: FakeWikiDB) -> None:
    with patch.object(wiki_service, "get_database", return_value=fake_db):
        with pytest.raises(ValueError, match="whitespace"):
            await wiki_service.search_wiki("u1", " needle")
        with pytest.raises(ValueError, match="single line"):
            await wiki_service.search_wiki("u1", "needle\nother")
        with pytest.raises(ValueError, match="NUL"):
            await wiki_service.search_wiki("u1", "needle\x00")
        with pytest.raises(ValueError, match="cannot exceed"):
            await wiki_service.search_wiki("u1", "x" * (wiki_service.MAX_WIKI_SEARCH_QUERY_CHARS + 1))


async def test_validate_wiki_expected_updated_at_rejects_repaired_timestamp_shapes() -> None:
    with pytest.raises(ValueError, match="whitespace"):
        wiki_service.validate_wiki_expected_updated_at(" 2026-05-24T12:00:00 ")
    with pytest.raises(ValueError, match="ISO datetime string"):
        wiki_service.validate_wiki_expected_updated_at(cast(Any, _dt()))
    with pytest.raises(ValueError, match="cannot exceed"):
        wiki_service.validate_wiki_expected_updated_at("2" * (wiki_service.MAX_WIKI_UPDATED_AT_CHARS + 1))
    with pytest.raises(ValueError, match="naive ISO"):
        wiki_service.validate_wiki_expected_updated_at("2026-05-24 12:00:00")
    with pytest.raises(ValueError, match="naive ISO"):
        wiki_service.validate_wiki_expected_updated_at("2026-05-24")
    with pytest.raises(ValueError, match="naive ISO"):
        wiki_service.validate_wiki_expected_updated_at("2026-05-24T12:00")
    with pytest.raises(ValueError, match="naive ISO"):
        wiki_service.validate_wiki_expected_updated_at("20260524T120000")
    with pytest.raises(ValueError, match="naive ISO"):
        wiki_service.validate_wiki_expected_updated_at("2026-05-24T12:00:00Z")
