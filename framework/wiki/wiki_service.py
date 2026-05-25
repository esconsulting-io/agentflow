"""Skill-like wiki memory service.

Wiki pages are user-owned markdown documents stored in ``wiki_pages``. They
hold synthesized, living knowledge; uploaded attachments remain the raw source
layer and do not need a wiki citation.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import re

from framework.database.base import (
    WikiDirectorySummaryData,
    WikiPageData,
    WikiPageSummaryData,
    WikiTreeEntryData,
)
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger

MAX_WIKI_PATH_CHARS = 500
MAX_WIKI_PAGE_CHARS = 64_000
MAX_WIKI_SEARCH_QUERY_CHARS = 500
MAX_WIKI_SEARCH_MATCHES = 50
MAX_WIKI_SEARCH_LINE_CHARS = 300
MAX_WIKI_UPDATED_AT_CHARS = 64
WIKI_EXPECTED_UPDATED_AT_PATTERN = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?$"
_EXPECTED_UPDATED_AT_RE = re.compile(WIKI_EXPECTED_UPDATED_AT_PATTERN)

logger = get_logger()


class WikiPageConflict(RuntimeError):
    """Raised when a CAS-guarded wiki write would clobber another update."""


class WikiPageNotFound(RuntimeError):
    """Raised when a requested wiki page does not exist."""


@dataclass(frozen=True, slots=True)
class WikiSearchMatch:
    path: str
    line_number: int
    text: str

    def render(self) -> str:
        return f"{self.path}:{self.line_number}: {self.text}"


def _validate_virtual_path(value: str, *, require_markdown: bool) -> str:
    if not isinstance(value, str):
        raise ValueError("path must be a string")
    if not value:
        raise ValueError("path is required")
    if value != value.strip():
        raise ValueError("path cannot include leading or trailing whitespace")
    if len(value) > MAX_WIKI_PATH_CHARS:
        raise ValueError(f"path cannot exceed {MAX_WIKI_PATH_CHARS} characters")
    if value.startswith("/"):
        raise ValueError("path must be relative to the wiki root")
    if "\\" in value:
        raise ValueError("path must use '/' separators")
    if any(char.isspace() for char in value):
        raise ValueError("path cannot contain whitespace")
    parts = value.split("/")
    for index, segment in enumerate(parts):
        if segment in {"", ".", ".."}:
            raise ValueError("path cannot contain empty, '.', or '..' segments")
        if segment.startswith("."):
            raise ValueError("path cannot contain hidden segments")
        if index < len(parts) - 1 and segment.endswith(".md"):
            raise ValueError("path directories cannot end with .md")
    if require_markdown and not value.endswith(".md"):
        raise ValueError("wiki page paths must end with .md")
    return value


def validate_wiki_page_path(path: str) -> str:
    """Validate a markdown page path relative to the wiki root."""
    return _validate_virtual_path(path, require_markdown=True)


def validate_wiki_directory_prefix(directory: str | None) -> str:
    """Validate a directory path and return the storage prefix for listing/search."""
    if directory is None or directory == "":
        return ""
    if not isinstance(directory, str):
        raise ValueError("directory must be a string")
    path = directory[:-1] if directory.endswith("/") else directory
    if not path:
        raise ValueError("directory must be relative to the wiki root")
    if path.endswith(".md"):
        raise ValueError("directory prefix must reference a directory, not a markdown page")
    return f"{_validate_virtual_path(path, require_markdown=False)}/"


def validate_wiki_page_content(content: str) -> str:
    if not isinstance(content, str):
        raise ValueError("content must be a string")
    if not content.strip():
        raise ValueError("content is required")
    if len(content) > MAX_WIKI_PAGE_CHARS:
        raise ValueError(f"wiki pages cannot exceed {MAX_WIKI_PAGE_CHARS} characters")
    return content


def validate_wiki_expected_updated_at(value: str | None) -> datetime | None:
    if value is None:
        return value
    if not isinstance(value, str) or not value:
        raise ValueError("expected_updated_at must be an ISO datetime string")
    if len(value) > MAX_WIKI_UPDATED_AT_CHARS:
        raise ValueError(f"expected_updated_at cannot exceed {MAX_WIKI_UPDATED_AT_CHARS} characters")
    if value != value.strip():
        raise ValueError("expected_updated_at cannot include leading or trailing whitespace")
    if not _EXPECTED_UPDATED_AT_RE.fullmatch(value):
        raise ValueError("expected_updated_at must match the naive ISO timestamp returned by load_wiki")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("expected_updated_at must match the naive ISO timestamp returned by load_wiki") from exc
    if parsed.tzinfo is not None:
        raise ValueError("expected_updated_at must match the naive ISO timestamp returned by load_wiki")
    return parsed


def validate_wiki_search_limit(limit: int) -> int:
    if type(limit) is not int:
        raise ValueError("limit must be an integer")
    if limit < 1:
        raise ValueError("limit must be at least 1")
    if limit > MAX_WIKI_SEARCH_MATCHES:
        raise ValueError(f"limit cannot exceed {MAX_WIKI_SEARCH_MATCHES}")
    return limit


def _bounded_line(text: str) -> str:
    if len(text) <= MAX_WIKI_SEARCH_LINE_CHARS:
        return text
    return f"{text[: MAX_WIKI_SEARCH_LINE_CHARS - 3]}..."


def _invalidate_prompt_cache(user_id: str) -> None:
    from framework.prompts.block_registry import invalidate_user_prompt_block_cache

    invalidate_user_prompt_block_cache(user_id=user_id)


async def get_wiki_page(user_id: str, path: str) -> WikiPageData | None:
    validated_path = validate_wiki_page_path(path)
    db = await get_database()
    return await db.get_wiki_page(user_id, validated_path)


async def list_wiki_page_summaries(
    user_id: str,
    *,
    directory: str | None = None,
    limit: int,
) -> list[WikiPageSummaryData]:
    if type(limit) is not int:
        raise ValueError("limit must be an integer")
    if limit < 1:
        raise ValueError("limit must be at least 1")
    prefix = validate_wiki_directory_prefix(directory)
    db = await get_database()
    return await db.list_wiki_page_summaries(user_id, prefix=prefix or None, limit=limit)


async def list_wiki_directory_summaries(user_id: str, *, limit: int) -> list[WikiDirectorySummaryData]:
    if type(limit) is not int:
        raise ValueError("limit must be an integer")
    if limit < 1:
        raise ValueError("limit must be at least 1")
    db = await get_database()
    return await db.list_wiki_directory_summaries(user_id, limit=limit)


async def list_wiki_tree_entries(
    user_id: str,
    *,
    directory: str | None = None,
    limit: int,
) -> list[WikiTreeEntryData]:
    if type(limit) is not int:
        raise ValueError("limit must be an integer")
    if limit < 1:
        raise ValueError("limit must be at least 1")
    prefix = validate_wiki_directory_prefix(directory)
    db = await get_database()
    return await db.list_wiki_tree_entries(user_id, prefix=prefix or None, limit=limit)


async def count_wiki_pages(user_id: str) -> int:
    db = await get_database()
    return await db.count_wiki_pages(user_id)


async def search_wiki(
    user_id: str,
    query: str,
    *,
    directory: str | None = None,
    limit: int = 20,
) -> list[WikiSearchMatch]:
    if not isinstance(query, str) or not query:
        raise ValueError("query is required")
    if query != query.strip():
        raise ValueError("query cannot include leading or trailing whitespace")
    search_query = query
    if len(search_query) > MAX_WIKI_SEARCH_QUERY_CHARS:
        raise ValueError(f"query cannot exceed {MAX_WIKI_SEARCH_QUERY_CHARS} characters")
    if "\n" in search_query or "\r" in search_query:
        raise ValueError("query must be a single line")
    query_lower = search_query.lower()
    validated_limit = validate_wiki_search_limit(limit)
    prefix = validate_wiki_directory_prefix(directory)

    db = await get_database()
    candidates = await db.search_wiki_page_candidates(
        user_id,
        search_query,
        prefix=prefix or None,
        limit=validated_limit,
    )
    matches: list[WikiSearchMatch] = []
    for page in candidates:
        if query_lower in page.path.lower():
            matches.append(WikiSearchMatch(path=page.path, line_number=0, text=f"[path] {page.path}"))
            if len(matches) >= validated_limit:
                break
        for line_number, line in enumerate(page.content.splitlines(), 1):
            if query_lower not in line.lower():
                continue
            matches.append(WikiSearchMatch(path=page.path, line_number=line_number, text=_bounded_line(line)))
            if len(matches) >= validated_limit:
                break
        if len(matches) >= validated_limit:
            break

    logger.info(
        "Wiki search completed",
        event="wiki_search",
        data={
            "owner_user_id": user_id,
            "query_length": len(search_query),
            "directory_prefix": prefix or None,
            "candidate_pages": len(candidates),
            "result_count": len(matches),
            "limit": validated_limit,
        },
    )
    return matches


async def upsert_wiki_page(
    user_id: str,
    path: str,
    content: str,
    *,
    expected_updated_at: datetime | None = None,
) -> WikiPageData:
    validated_path = validate_wiki_page_path(path)
    validated_content = validate_wiki_page_content(content)
    db = await get_database()
    page = await db.upsert_wiki_page(
        user_id,
        validated_path,
        validated_content,
        expected_updated_at=expected_updated_at,
        check_cas=True,
    )
    if page is None:
        raise WikiPageConflict(f"wiki page {validated_path!r} was modified concurrently")
    _invalidate_prompt_cache(user_id)
    return page


async def edit_wiki_page(
    user_id: str,
    path: str,
    old_text: str,
    new_text: str,
    *,
    expected_updated_at: datetime,
) -> WikiPageData:
    if not isinstance(old_text, str) or not old_text:
        raise ValueError("old_text is required")
    if not isinstance(new_text, str):
        raise ValueError("new_text must be a string")
    if expected_updated_at is None:
        raise ValueError("expected_updated_at is required")

    validated_path = validate_wiki_page_path(path)
    db = await get_database()
    current = await db.get_wiki_page(user_id, validated_path)
    if current is None:
        raise WikiPageNotFound(f"wiki page {validated_path!r} was not found")
    if current.updated_at != expected_updated_at:
        raise WikiPageConflict(f"wiki page {validated_path!r} was modified concurrently")

    occurrences = current.content.count(old_text)
    if occurrences == 0:
        raise ValueError("old_text was not found in the page")
    if occurrences > 1:
        raise ValueError("old_text appears multiple times; provide a more specific edit")

    updated_content = current.content.replace(old_text, new_text, 1)
    validate_wiki_page_content(updated_content)
    page = await db.upsert_wiki_page(
        user_id,
        validated_path,
        updated_content,
        expected_updated_at=expected_updated_at,
        check_cas=True,
    )
    if page is None:
        raise WikiPageConflict(f"wiki page {validated_path!r} was modified concurrently")
    _invalidate_prompt_cache(user_id)
    return page


async def delete_wiki_page(
    user_id: str,
    path: str,
    *,
    expected_updated_at: datetime,
) -> None:
    if expected_updated_at is None:
        raise ValueError("expected_updated_at is required")

    validated_path = validate_wiki_page_path(path)
    db = await get_database()
    deleted = await db.delete_wiki_page(user_id, validated_path, expected_updated_at=expected_updated_at)
    if deleted is None:
        raise WikiPageConflict(f"wiki page {validated_path!r} was modified concurrently")
    if not deleted:
        raise WikiPageNotFound(f"wiki page {validated_path!r} was not found")
    _invalidate_prompt_cache(user_id)
