from __future__ import annotations

from datetime import datetime, timedelta
import importlib
from typing import Any, cast
from unittest.mock import patch

import pytest

from framework.database.base import WikiDirectorySummaryData, WikiPageData, WikiPageSummaryData, WikiTreeEntryData
from framework.database.migration_models import WikiPage
from framework.wiki import wiki_service

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _dt(second: int = 0) -> datetime:
    return datetime(2026, 5, 24, 12, 0, second)


class FakeWikiDB:
    def __init__(self) -> None:
        self.pages: dict[tuple[str, str], WikiPageData] = {}
        self._clock = _dt()

    def _next_timestamp(self) -> datetime:
        self._clock += timedelta(seconds=1)
        return self._clock

    async def get_wiki_page(self, owner_user_id: str, path: str) -> WikiPageData | None:
        return self.pages.get((owner_user_id, path))

    async def count_wiki_pages(self, owner_user_id: str) -> int:
        return sum(1 for user_id, _ in self.pages if user_id == owner_user_id)

    async def list_wiki_page_summaries(
        self,
        owner_user_id: str,
        *,
        prefix: str | None = None,
        limit: int,
    ) -> list[WikiPageSummaryData]:
        rows = [
            WikiPageSummaryData(
                owner_user_id=page.owner_user_id,
                path=page.path,
                size_chars=len(page.content),
                created_at=page.created_at,
                updated_at=page.updated_at,
            )
            for (user_id, path), page in self.pages.items()
            if user_id == owner_user_id and (not prefix or path.startswith(prefix))
        ]
        rows.sort(key=lambda row: row.path)
        return rows[:limit]

    async def list_wiki_directory_summaries(
        self,
        owner_user_id: str,
        *,
        limit: int,
    ) -> list[WikiDirectorySummaryData]:
        counts: dict[str, int] = {}
        for user_id, path in self.pages:
            if user_id != owner_user_id or "/" not in path:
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
        prefix: str | None = None,
        limit: int,
    ) -> list[WikiTreeEntryData]:
        prefix = prefix or ""
        directories: dict[str, int] = {}
        pages: list[WikiTreeEntryData] = []
        for (user_id, path), page in self.pages.items():
            if user_id != owner_user_id or (prefix and not path.startswith(prefix)):
                continue
            relative_path = path[len(prefix) :]
            if "/" in relative_path:
                child = relative_path.split("/", 1)[0]
                directories[f"{prefix}{child}"] = directories.get(f"{prefix}{child}", 0) + 1
                continue
            pages.append(
                WikiTreeEntryData(
                    kind="page",
                    path=path,
                    size_chars=len(page.content),
                    created_at=page.created_at,
                    updated_at=page.updated_at,
                )
            )
        entries = [
            WikiTreeEntryData(kind="directory", path=path, page_count=page_count)
            for path, page_count in directories.items()
        ]
        entries.extend(pages)
        entries.sort(key=lambda entry: (entry.kind != "directory", entry.path))
        return entries[:limit]

    async def search_wiki_page_candidates(
        self,
        owner_user_id: str,
        query: str,
        *,
        prefix: str | None = None,
        limit: int,
    ) -> list[WikiPageData]:
        query_lower = query.lower()
        rows = [
            page
            for (user_id, path), page in self.pages.items()
            if user_id == owner_user_id
            and (not prefix or path.startswith(prefix))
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
        expected_updated_at: datetime | None = None,
        check_cas: bool = False,
    ) -> WikiPageData | None:
        key = (owner_user_id, path)
        existing = self.pages.get(key)
        if check_cas:
            expected_present = expected_updated_at is not None
            if (existing is not None) != expected_present:
                return None
            if existing is not None and existing.updated_at != expected_updated_at:
                return None
        now = self._next_timestamp()
        page = WikiPageData(
            owner_user_id=owner_user_id,
            path=path,
            content=content,
            created_at=existing.created_at if existing else now,
            updated_at=now,
        )
        self.pages[key] = page
        return page

    async def delete_wiki_page(
        self,
        owner_user_id: str,
        path: str,
        *,
        expected_updated_at: datetime,
    ) -> bool | None:
        key = (owner_user_id, path)
        existing = self.pages.get(key)
        if existing is None:
            return False
        if existing.updated_at != expected_updated_at:
            return None
        del self.pages[key]
        return True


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


async def test_validate_wiki_directory_prefix_accepts_nested_directory() -> None:
    assert wiki_service.validate_wiki_directory_prefix("projects/acme") == "projects/acme/"
    assert wiki_service.validate_wiki_directory_prefix("projects/acme/") == "projects/acme/"
    assert wiki_service.validate_wiki_directory_prefix(None) == ""


async def test_validate_wiki_search_limit_rejects_over_max() -> None:
    with pytest.raises(ValueError, match="cannot exceed"):
        wiki_service.validate_wiki_search_limit(wiki_service.MAX_WIKI_SEARCH_MATCHES + 1)


async def test_list_wiki_tree_entries_returns_immediate_children_only(fake_db: FakeWikiDB) -> None:
    with patch.object(wiki_service, "get_database", return_value=fake_db):
        await wiki_service.upsert_wiki_page("u1", "home.md", "# Home")
        await wiki_service.upsert_wiki_page("u1", "projects/acme.md", "# Acme")
        await wiki_service.upsert_wiki_page("u1", "projects/acme/launch.md", "# Launch")
        await wiki_service.upsert_wiki_page("u1", "topics/memory.md", "# Memory")

        root_entries = await wiki_service.list_wiki_tree_entries("u1", limit=10)
        project_entries = await wiki_service.list_wiki_tree_entries("u1", directory="projects", limit=10)

    assert [(entry.kind, entry.path) for entry in root_entries] == [
        ("directory", "projects"),
        ("directory", "topics"),
        ("page", "home.md"),
    ]
    assert [(entry.kind, entry.path) for entry in project_entries] == [
        ("directory", "projects/acme"),
        ("page", "projects/acme.md"),
    ]


async def test_validate_wiki_page_content_rejects_blank() -> None:
    with pytest.raises(ValueError, match="content is required"):
        wiki_service.validate_wiki_page_content("")
    with pytest.raises(ValueError, match="content is required"):
        wiki_service.validate_wiki_page_content(" \n ")


async def test_wiki_model_and_migration_shape() -> None:
    migration = importlib.import_module("migrations.versions.0073_add_wiki_pages")
    assert migration.down_revision == "0072_merge_conversation_prompt_heads"
    assert WikiPage.__tablename__ == "wiki_pages"
    assert {column.name for column in WikiPage.__table__.primary_key.columns} == {"owner_user_id", "path"}
    assert set(WikiPage.__table__.columns.keys()) == {
        "owner_user_id",
        "path",
        "content",
        "created_at",
        "updated_at",
    }
    assert "idx_wiki_pages_owner_updated" not in {index.name for index in WikiPage.__table__.indexes}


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
        with pytest.raises(ValueError, match="multiple"):
            await wiki_service.edit_wiki_page(
                "u1",
                "home.md",
                "repeat",
                "x",
                expected_updated_at=created.updated_at,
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
        matches = await wiki_service.search_wiki("u1", "needle", limit=5)

    rendered = [match.render() for match in matches]
    assert rendered[0] == "projects/needle.md:0: [path] projects/needle.md"
    assert rendered[1] == "topics/search.md:2:   needle indented"
    assert rendered[2].startswith("topics/search.md:3: needle ")
    assert len(rendered[2]) < 360


async def test_search_wiki_passes_prefix_and_limit_to_database(fake_db: FakeWikiDB) -> None:
    with patch.object(wiki_service, "get_database", return_value=fake_db):
        await wiki_service.upsert_wiki_page("u1", "projects/acme.md", "needle")
        await wiki_service.upsert_wiki_page("u1", "topics/acme.md", "needle")
        matches = await wiki_service.search_wiki("u1", "needle", directory="projects", limit=1)

    assert [match.path for match in matches] == ["projects/acme.md"]


async def test_search_wiki_rejects_multiline_query(fake_db: FakeWikiDB) -> None:
    with patch.object(wiki_service, "get_database", return_value=fake_db):
        with pytest.raises(ValueError, match="whitespace"):
            await wiki_service.search_wiki("u1", " needle")
        with pytest.raises(ValueError, match="single line"):
            await wiki_service.search_wiki("u1", "needle\nother")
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
