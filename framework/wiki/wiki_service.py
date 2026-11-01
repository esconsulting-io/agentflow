"""Skill-like wiki memory service.

Wiki pages are user-owned markdown documents stored in ``wiki_pages``. They
hold synthesized, living knowledge; uploaded attachments remain the raw source
layer and do not need a wiki citation.
"""

from __future__ import annotations

import base64
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import re
from typing import TYPE_CHECKING, Literal

from framework.database.base import (
    WikiDirectorySummaryData,
    WikiPageData,
    WikiPageSummaryData,
    WikiPageWriteStatus,
    WikiTreeEntryData,
)
from framework.database.connection import get_database
from framework.execution.runtime_partition import current_personal_scope_partition
from framework.logging.enhanced_logger import get_logger
from framework.utils.prompt_read_budget import prompt_database_read

MAX_WIKI_PATH_CHARS = 500

if TYPE_CHECKING:
    from framework.memory.maintenance_progress import MaintenanceClaim
MAX_WIKI_CURSOR_CHARS = 1024
MAX_WIKI_PAGE_CHARS = 64_000
MAX_WIKI_SEARCH_QUERY_CHARS = 500
MAX_WIKI_SEARCH_MATCHES = 50
MAX_WIKI_SEARCH_LINE_CHARS = 300
MAX_WIKI_SEARCH_CURSOR_CHARS = 4096
MAX_WIKI_UPDATED_AT_CHARS = 64
WIKI_EXPECTED_UPDATED_AT_PATTERN = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?$"
_EXPECTED_UPDATED_AT_RE = re.compile(WIKI_EXPECTED_UPDATED_AT_PATTERN)
_CURATION_TERM_RE = re.compile(r"[^\W_][\w-]{2,}")
_CURATION_STOP_WORDS = frozenset(
    {
        "about",
        "after",
        "agent",
        "also",
        "before",
        "being",
        "conversation",
        "could",
        "from",
        "have",
        "into",
        "just",
        "more",
        "should",
        "that",
        "their",
        "then",
        "there",
        "these",
        "they",
        "this",
        "user",
        "using",
        "want",
        "were",
        "what",
        "when",
        "where",
        "which",
        "with",
        "would",
        "your",
    }
)
MAX_WIKI_CURATION_QUERY_TERMS = 12

logger = get_logger()


def active_wiki_scope_partition() -> str | None:
    """Bind Personal Wiki to the active signed-session, selected-scope, or background partition."""
    return current_personal_scope_partition()


def _scope_partition_kwargs(scope_partition_key: str | None) -> dict[str, str]:
    return {"scope_partition_key": scope_partition_key} if scope_partition_key is not None else {}


@dataclass(frozen=True, slots=True)
class WikiScopePartition:
    """An explicit Wiki partition for work that outlives request context.

    ``None`` deliberately addresses the legacy quarantine. Passing this wrapper
    is distinct from omitting ``partition`` on a service call, which resolves
    the active signed runtime-session partition.
    """

    scope_partition_key: str | None

    def __post_init__(self) -> None:
        value = self.scope_partition_key
        if value is not None and (not isinstance(value, str) or not value or value != value.strip()):
            raise ValueError("scope_partition_key must be a non-empty exact string or null")


def _resolved_partition_kwargs(partition: WikiScopePartition | None) -> dict[str, str]:
    return _scope_partition_kwargs(_resolved_partition_key(partition))


def _resolved_partition_key(partition: WikiScopePartition | None) -> str | None:
    if partition is None:
        return active_wiki_scope_partition()
    return partition.scope_partition_key


class WikiPageConflict(RuntimeError):
    """Raised when a CAS-guarded wiki write would clobber a version the caller did not read."""

    def __init__(self, path: str, current_updated_at: datetime | None, *, reason: str = "changed after it was read"):
        super().__init__(f"wiki page {path!r} {reason}")
        self.path = path
        self.current_updated_at = current_updated_at


class WikiPageExists(WikiPageConflict):
    """Raised when a create (no CAS token) targets a path that already holds a page."""

    def __init__(self, path: str) -> None:
        super().__init__(path, None, reason="already exists")


class WikiPageNotFound(RuntimeError):
    """Raised when a requested wiki page does not exist."""

    def __init__(self, path: str) -> None:
        super().__init__(f"wiki page {path!r} was not found")
        self.path = path


class WikiPageMoveCollision(RuntimeError):
    """Raised when a wiki move destination already exists."""

    def __init__(self, destination_path: str) -> None:
        super().__init__(f"wiki page {destination_path!r} already exists")
        self.destination_path = destination_path


class WikiEditTextNotFound(ValueError):
    """Raised when an edit's ``old_text`` does not occur in the page."""

    def __init__(self) -> None:
        super().__init__("old_text was not found in the page")


class WikiEditTextAmbiguous(ValueError):
    """Raised when an edit's ``old_text`` occurs more than once in the page."""

    def __init__(self, occurrences: int) -> None:
        super().__init__(f"old_text appears {occurrences} times; provide a more specific edit")
        self.occurrences = occurrences


@dataclass(frozen=True, slots=True)
class WikiSearchMatch:
    path: str
    line_number: int
    snippet: str
    match_type: Literal["path", "content"]

    def __post_init__(self) -> None:
        validate_wiki_page_path(self.path)
        if self.match_type == "path" and self.line_number != 0:
            raise ValueError("path matches must use line_number 0")
        if self.match_type == "content" and self.line_number < 1:
            raise ValueError("content matches must use a positive line_number")

    def render(self) -> str:
        if self.match_type == "path":
            return f"{self.path} (path match)"
        return f"{self.path}:{self.line_number}: {self.snippet}"


@dataclass(frozen=True, slots=True)
class WikiSearchPage:
    matches: list[WikiSearchMatch]
    next_cursor: str | None
    has_more: bool

    def __post_init__(self) -> None:
        _validate_pagination(self.next_cursor, self.has_more)
        coordinates = [(match.path, match.line_number) for match in self.matches]
        if len(coordinates) != len(set(coordinates)):
            raise ValueError("wiki search matches must have unique path and line_number coordinates")


@dataclass(frozen=True, slots=True)
class _WikiSearchCursor:
    scope: str
    path: str
    line_number: int


@dataclass(frozen=True, slots=True)
class WikiPageSummaryPage:
    entries: list[WikiPageSummaryData]
    next_cursor: str | None
    has_more: bool

    def __post_init__(self) -> None:
        _validate_pagination(self.next_cursor, self.has_more)


@dataclass(frozen=True, slots=True)
class WikiTreePage:
    entries: list[WikiTreeEntryData]
    next_cursor: str | None
    has_more: bool

    def __post_init__(self) -> None:
        _validate_pagination(self.next_cursor, self.has_more)


@dataclass(frozen=True, slots=True)
class _WikiListCursor:
    kind: Literal["directory", "page"]
    path: str
    scope: str | None


def _validate_pagination(next_cursor: str | None, has_more: bool) -> None:
    if has_more:
        if not isinstance(next_cursor, str) or not next_cursor:
            raise ValueError("next_cursor must be a non-empty string when has_more is true")
    elif next_cursor is not None:
        raise ValueError("next_cursor must be null when has_more is false")


def _wiki_list_cursor_scope(
    *,
    user_id: str,
    scope_partition_key: str | None,
    prefix: str,
    kind: Literal["tree", "page"],
) -> str:
    payload = json.dumps(
        [user_id, scope_partition_key, prefix, kind],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(payload).hexdigest()


def _encode_wiki_list_cursor(kind: Literal["directory", "page"], path: str, *, scope: str | None) -> str:
    if scope is not None:
        payload_data = {"kind": kind, "path": path, "scope": scope, "version": 2}
    else:
        payload_data = {"kind": kind, "path": path, "version": 1}
    payload = json.dumps(payload_data, separators=(",", ":"), sort_keys=True)
    return base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")


def _decode_wiki_list_cursor(cursor: str, *, partitioned: bool) -> _WikiListCursor:
    if not isinstance(cursor, str) or not cursor:
        raise ValueError("cursor must be a non-empty string")
    if cursor != cursor.strip():
        raise ValueError("cursor cannot include leading or trailing whitespace")
    if len(cursor) > MAX_WIKI_CURSOR_CHARS:
        raise ValueError(f"cursor cannot exceed {MAX_WIKI_CURSOR_CHARS} characters")
    try:
        padding = "=" * (-len(cursor) % 4)
        decoded = base64.b64decode(f"{cursor}{padding}", altchars=b"-_", validate=True).decode()
        payload = json.loads(decoded)
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError("cursor is invalid") from exc
    expected_keys = {"kind", "path", "scope", "version"} if partitioned else {"kind", "path", "version"}
    expected_version = 2 if partitioned else 1
    if not isinstance(payload, dict) or set(payload) != expected_keys:
        raise ValueError("cursor is invalid")
    if payload["version"] != expected_version or type(payload["version"]) is not int:
        raise ValueError("cursor is invalid")
    kind = payload["kind"]
    path = payload["path"]
    scope = payload.get("scope")
    if kind not in {"directory", "page"} or not isinstance(path, str):
        raise ValueError("cursor is invalid")
    if partitioned and (not isinstance(scope, str) or not scope):
        raise ValueError("cursor is invalid")
    if _encode_wiki_list_cursor(kind, path, scope=scope) != cursor:
        raise ValueError("cursor is invalid")
    return _WikiListCursor(kind=kind, path=path, scope=scope)


def _validate_page_cursor(
    cursor: str | None,
    *,
    prefix: str,
    user_id: str,
    scope_partition_key: str | None,
) -> str | None:
    if cursor is None:
        return None
    partitioned = scope_partition_key is not None
    decoded = _decode_wiki_list_cursor(cursor, partitioned=partitioned)
    if decoded.kind != "page":
        raise ValueError("cursor is invalid for a wiki page list")
    validated_path = validate_wiki_page_path(decoded.path)
    if prefix and not validated_path.startswith(prefix):
        raise ValueError("cursor is outside the requested directory")
    if partitioned:
        expected_scope = _wiki_list_cursor_scope(
            user_id=user_id,
            scope_partition_key=scope_partition_key,
            prefix=prefix,
            kind="page",
        )
        if decoded.scope != expected_scope:
            raise ValueError("cursor does not match the current wiki partition")
    return validated_path


def _validate_tree_cursor(
    cursor: str | None,
    *,
    prefix: str,
    user_id: str,
    scope_partition_key: str | None,
) -> _WikiListCursor | None:
    if cursor is None:
        return None
    partitioned = scope_partition_key is not None
    decoded = _decode_wiki_list_cursor(cursor, partitioned=partitioned)
    if decoded.kind == "page":
        validated_path = validate_wiki_page_path(decoded.path)
    else:
        validated_path = _validate_virtual_path(decoded.path, require_markdown=False)
        if validated_path.endswith(".md"):
            raise ValueError("cursor directory path cannot end with .md")
    if prefix:
        if not validated_path.startswith(prefix):
            raise ValueError("cursor is outside the requested directory")
        relative_path = validated_path[len(prefix) :]
    else:
        relative_path = validated_path
    if "/" in relative_path:
        raise ValueError("cursor must reference an immediate child of the requested directory")
    if partitioned:
        expected_scope = _wiki_list_cursor_scope(
            user_id=user_id,
            scope_partition_key=scope_partition_key,
            prefix=prefix,
            kind="tree",
        )
        if decoded.scope != expected_scope:
            raise ValueError("cursor does not match the current wiki partition")
    return _WikiListCursor(kind=decoded.kind, path=validated_path, scope=decoded.scope)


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
    if "\x00" in value:
        raise ValueError("path cannot contain NUL")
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
    if directory is None:
        return ""
    if not isinstance(directory, str):
        raise ValueError("directory must be a string")
    if not directory:
        raise ValueError("directory cannot be empty; omit it to address the wiki root")
    if directory.endswith("/"):
        raise ValueError("directory cannot end with '/'")
    if directory.endswith(".md"):
        raise ValueError("directory prefix must reference a directory, not a markdown page")
    return f"{_validate_virtual_path(directory, require_markdown=False)}/"


def validate_wiki_page_content(content: str) -> str:
    if not isinstance(content, str):
        raise ValueError("content must be a string")
    if not content.strip():
        raise ValueError("content is required")
    if "\x00" in content:
        raise ValueError("content cannot contain NUL")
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
    if parsed == datetime.max:
        raise ValueError("expected_updated_at must be earlier than the maximum supported datetime")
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


def _encode_search_cursor(cursor: _WikiSearchCursor, *, partitioned: bool = False) -> str:
    payload = {
        "v": 2 if partitioned else 1,
        "scope": cursor.scope,
        "path": cursor.path,
        "line_number": cursor.line_number,
    }
    encoded = base64.urlsafe_b64encode(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")
    return encoded.rstrip("=")


def _search_cursor_scope(
    user_id: str,
    query: str,
    directory_prefix: str,
    scope_partition_key: str | None = None,
) -> str:
    scope_values = (
        [user_id, scope_partition_key, query, directory_prefix]
        if scope_partition_key is not None
        else [user_id, query, directory_prefix]
    )
    payload = json.dumps(scope_values, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _decode_search_cursor(
    cursor: str,
    *,
    user_id: str,
    query: str,
    directory_prefix: str,
    scope_partition_key: str | None = None,
) -> _WikiSearchCursor:
    if not isinstance(cursor, str) or not cursor:
        raise ValueError("cursor must be a non-empty string")
    if cursor != cursor.strip():
        raise ValueError("cursor cannot include leading or trailing whitespace")
    if len(cursor) > MAX_WIKI_SEARCH_CURSOR_CHARS:
        raise ValueError(f"cursor cannot exceed {MAX_WIKI_SEARCH_CURSOR_CHARS} characters")
    try:
        padded = cursor + ("=" * (-len(cursor) % 4))
        decoded = base64.b64decode(padded, altchars=b"-_", validate=True).decode("utf-8")
        payload = json.loads(decoded)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("cursor is invalid") from exc
    if not isinstance(payload, dict) or set(payload) != {
        "v",
        "scope",
        "path",
        "line_number",
    }:
        raise ValueError("cursor is invalid")
    partitioned = scope_partition_key is not None
    expected_version = 2 if partitioned else 1
    if type(payload["v"]) is not int or payload["v"] != expected_version:
        raise ValueError("cursor is invalid")
    scope = _search_cursor_scope(user_id, query, directory_prefix, scope_partition_key)
    if payload["scope"] != scope:
        raise ValueError("cursor does not match the current search")
    try:
        path = validate_wiki_page_path(payload["path"])
    except ValueError as exc:
        raise ValueError("cursor is invalid") from exc
    line_number = payload["line_number"]
    if type(line_number) is not int or line_number < 0:
        raise ValueError("cursor is invalid")
    decoded_cursor = _WikiSearchCursor(
        scope=scope,
        path=path,
        line_number=line_number,
    )
    if _encode_search_cursor(decoded_cursor, partitioned=partitioned) != cursor:
        raise ValueError("cursor is invalid")
    return decoded_cursor


def _page_search_matches(page: WikiPageData, query_lower: str) -> list[WikiSearchMatch]:
    matches: list[WikiSearchMatch] = []
    if query_lower in page.path.lower():
        matches.append(
            WikiSearchMatch(
                path=page.path,
                line_number=0,
                snippet=_bounded_line(page.path),
                match_type="path",
            )
        )
    for line_number, line in enumerate(page.content.splitlines(), 1):
        if query_lower not in line.lower():
            continue
        matches.append(
            WikiSearchMatch(
                path=page.path,
                line_number=line_number,
                snippet=_bounded_line(line),
                match_type="content",
            )
        )
    return matches


def _invalidate_prompt_cache(user_id: str) -> None:
    from framework.prompts.block_registry import invalidate_user_prompt_block_cache

    invalidate_user_prompt_block_cache(user_id=user_id)


async def get_wiki_page(
    user_id: str,
    path: str,
    *,
    partition: WikiScopePartition | None = None,
) -> WikiPageData | None:
    validated_path = validate_wiki_page_path(path)
    db = await get_database()
    return await db.get_wiki_page(user_id, validated_path, **_resolved_partition_kwargs(partition))


async def list_wiki_page_summaries(
    user_id: str,
    *,
    directory: str | None = None,
    limit: int,
    partition: WikiScopePartition | None = None,
) -> list[WikiPageSummaryData]:
    if type(limit) is not int:
        raise ValueError("limit must be an integer")
    if limit < 1:
        raise ValueError("limit must be at least 1")
    prefix = validate_wiki_directory_prefix(directory)
    db = await get_database()
    async with prompt_database_read(db):
        return await db.list_wiki_page_summaries(
            user_id,
            prefix=prefix,
            limit=limit,
            **_resolved_partition_kwargs(partition),
        )


async def list_wiki_page_summary_page(
    user_id: str,
    *,
    directory: str | None = None,
    cursor: str | None = None,
    limit: int,
    partition: WikiScopePartition | None = None,
) -> WikiPageSummaryPage:
    if type(limit) is not int:
        raise ValueError("limit must be an integer")
    if limit < 1:
        raise ValueError("limit must be at least 1")
    prefix = validate_wiki_directory_prefix(directory)
    scope_partition_key = _resolved_partition_key(partition)
    after_path = _validate_page_cursor(
        cursor,
        prefix=prefix,
        user_id=user_id,
        scope_partition_key=scope_partition_key,
    )
    db = await get_database()
    rows = await db.list_wiki_page_summaries(
        user_id,
        **_scope_partition_kwargs(scope_partition_key),
        prefix=prefix,
        after_path=after_path,
        limit=limit + 1,
    )
    entries = rows[:limit]
    has_more = len(rows) > limit
    next_cursor = (
        _encode_wiki_list_cursor(
            "page",
            entries[-1].path,
            scope=(
                _wiki_list_cursor_scope(
                    user_id=user_id,
                    scope_partition_key=scope_partition_key,
                    prefix=prefix,
                    kind="page",
                )
                if scope_partition_key is not None
                else None
            ),
        )
        if has_more
        else None
    )
    return WikiPageSummaryPage(entries=entries, next_cursor=next_cursor, has_more=has_more)


def select_wiki_curation_terms(conversation_text: str) -> list[str]:
    """Return a bounded, frequency-ranked lexical query for Wiki curation."""
    if not isinstance(conversation_text, str):
        raise ValueError("conversation_text must be a string")
    normalized_terms = [
        match.group(0).lower()
        for match in _CURATION_TERM_RE.finditer(conversation_text)
        if 4 <= len(match.group(0)) <= 64 and match.group(0).lower() not in _CURATION_STOP_WORDS
    ]
    counts = Counter(normalized_terms)
    first_position: dict[str, int] = {}
    for index, term in enumerate(normalized_terms):
        first_position.setdefault(term, index)
    return sorted(counts, key=lambda term: (-counts[term], first_position[term], term))[:MAX_WIKI_CURATION_QUERY_TERMS]


async def list_relevant_wiki_page_summaries(
    user_id: str,
    conversation_text: str,
    *,
    limit: int,
    partition: WikiScopePartition | None = None,
) -> list[WikiPageSummaryData]:
    """List only pages lexically related to the settled conversation."""
    if type(limit) is not int:
        raise ValueError("limit must be an integer")
    if limit < 1:
        raise ValueError("limit must be at least 1")
    terms = select_wiki_curation_terms(conversation_text)
    if not terms:
        return []
    db = await get_database()
    return await db.list_relevant_wiki_page_summaries(
        user_id,
        terms=terms,
        limit=limit,
        **_resolved_partition_kwargs(partition),
    )


async def list_wiki_directory_summaries(
    user_id: str,
    *,
    limit: int,
    partition: WikiScopePartition | None = None,
) -> list[WikiDirectorySummaryData]:
    if type(limit) is not int:
        raise ValueError("limit must be an integer")
    if limit < 1:
        raise ValueError("limit must be at least 1")
    db = await get_database()
    async with prompt_database_read(db):
        return await db.list_wiki_directory_summaries(
            user_id,
            limit=limit,
            **_resolved_partition_kwargs(partition),
        )


async def list_wiki_tree_page(
    user_id: str,
    *,
    directory: str | None = None,
    cursor: str | None = None,
    limit: int,
    partition: WikiScopePartition | None = None,
) -> WikiTreePage:
    if type(limit) is not int:
        raise ValueError("limit must be an integer")
    if limit < 1:
        raise ValueError("limit must be at least 1")
    prefix = validate_wiki_directory_prefix(directory)
    scope_partition_key = _resolved_partition_key(partition)
    after = _validate_tree_cursor(
        cursor,
        prefix=prefix,
        user_id=user_id,
        scope_partition_key=scope_partition_key,
    )
    db = await get_database()
    rows = await db.list_wiki_tree_entries(
        user_id,
        **_scope_partition_kwargs(scope_partition_key),
        prefix=prefix,
        after_kind=after.kind if after is not None else None,
        after_path=after.path if after is not None else None,
        limit=limit + 1,
    )
    entries = rows[:limit]
    has_more = len(rows) > limit
    next_cursor = None
    if has_more:
        last_entry = entries[-1]
        if last_entry.kind == "directory":
            cursor_kind: Literal["directory", "page"] = "directory"
        elif last_entry.kind == "page":
            cursor_kind = "page"
        else:
            raise RuntimeError(f"Unsupported wiki tree entry kind: {last_entry.kind}")
        next_cursor = _encode_wiki_list_cursor(
            cursor_kind,
            last_entry.path,
            scope=(
                _wiki_list_cursor_scope(
                    user_id=user_id,
                    scope_partition_key=scope_partition_key,
                    prefix=prefix,
                    kind="tree",
                )
                if scope_partition_key is not None
                else None
            ),
        )
    return WikiTreePage(entries=entries, next_cursor=next_cursor, has_more=has_more)


async def count_wiki_pages(user_id: str, *, partition: WikiScopePartition | None = None) -> int:
    db = await get_database()
    return await db.count_wiki_pages(user_id, **_resolved_partition_kwargs(partition))


async def search_wiki(
    user_id: str,
    query: str,
    *,
    directory: str | None = None,
    limit: int = 20,
    cursor: str | None = None,
    partition: WikiScopePartition | None = None,
) -> WikiSearchPage:
    if not isinstance(query, str) or not query:
        raise ValueError("query is required")
    if query != query.strip():
        raise ValueError("query cannot include leading or trailing whitespace")
    search_query = query
    if len(search_query) > MAX_WIKI_SEARCH_QUERY_CHARS:
        raise ValueError(f"query cannot exceed {MAX_WIKI_SEARCH_QUERY_CHARS} characters")
    if "\n" in search_query or "\r" in search_query:
        raise ValueError("query must be a single line")
    if "\x00" in search_query:
        raise ValueError("query cannot contain NUL")
    query_lower = search_query.lower()
    validated_limit = validate_wiki_search_limit(limit)
    prefix = validate_wiki_directory_prefix(directory)
    scope_partition_key = _resolved_partition_key(partition)
    decoded_cursor = (
        _decode_search_cursor(
            cursor,
            user_id=user_id,
            query=search_query,
            directory_prefix=prefix,
            scope_partition_key=scope_partition_key,
        )
        if cursor
        else None
    )

    db = await get_database()
    candidates = await db.search_wiki_page_candidates(
        user_id,
        search_query,
        **_scope_partition_kwargs(scope_partition_key),
        prefix=prefix,
        after_path=decoded_cursor.path if decoded_cursor else None,
        limit=validated_limit + 2,
    )
    matches: list[WikiSearchMatch] = []
    for page in candidates:
        page_matches = _page_search_matches(page, query_lower)
        for match in page_matches:
            if decoded_cursor and match.path == decoded_cursor.path and match.line_number <= decoded_cursor.line_number:
                continue
            matches.append(match)
            if len(matches) > validated_limit:
                break
        if len(matches) > validated_limit:
            break

    has_more = len(matches) > validated_limit
    page_matches = matches[:validated_limit]
    next_cursor = None
    if has_more:
        last_match = page_matches[-1]
        next_cursor = _encode_search_cursor(
            _WikiSearchCursor(
                scope=_search_cursor_scope(user_id, search_query, prefix, scope_partition_key),
                path=last_match.path,
                line_number=last_match.line_number,
            ),
            partitioned=scope_partition_key is not None,
        )

    logger.info(
        "Wiki search completed",
        event="wiki_search",
        data={
            "owner_user_id": user_id,
            "query_length": len(search_query),
            "directory_prefix": prefix,
            "candidate_pages": len(candidates),
            "result_count": len(page_matches),
            "limit": validated_limit,
            "has_cursor": decoded_cursor is not None,
            "has_more": has_more,
        },
    )
    return WikiSearchPage(matches=page_matches, next_cursor=next_cursor, has_more=has_more)


async def upsert_wiki_page(
    user_id: str,
    path: str,
    content: str,
    *,
    expected_updated_at: datetime | None = None,
    maintenance_claim: MaintenanceClaim | None = None,
    partition: WikiScopePartition | None = None,
    agent_id: str | None = None,
) -> WikiPageData:
    """Create a page, or replace one (recording its prior content in the page history)."""
    validated_path = validate_wiki_page_path(path)
    validated_content = validate_wiki_page_content(content)
    db = await get_database()
    scope_partition_kwargs = _resolved_partition_kwargs(partition)
    result = await db.upsert_wiki_page(
        user_id,
        validated_path,
        validated_content,
        **scope_partition_kwargs,
        expected_updated_at=expected_updated_at,
        check_cas=True,
        maintenance_claim=maintenance_claim,
        history_op="replaced",
        agent_id=agent_id,
    )
    page = await _require_saved_wiki_page(result, user_id, validated_path, scope_partition_kwargs)
    _invalidate_prompt_cache(user_id)
    return page


async def edit_wiki_page(
    user_id: str,
    path: str,
    old_text: str,
    new_text: str,
    *,
    expected_updated_at: datetime,
    maintenance_claim: MaintenanceClaim | None = None,
    partition: WikiScopePartition | None = None,
    agent_id: str | None = None,
) -> WikiPageData:
    """Replace one exact passage, recording the page's prior content in its history."""
    if not isinstance(old_text, str) or not old_text:
        raise ValueError("old_text is required")
    if not isinstance(new_text, str):
        raise ValueError("new_text must be a string")
    if expected_updated_at is None:
        raise ValueError("expected_updated_at is required")

    validated_path = validate_wiki_page_path(path)
    db = await get_database()
    scope_partition_kwargs = _resolved_partition_kwargs(partition)
    current = await db.get_wiki_page(user_id, validated_path, **scope_partition_kwargs)
    if current is None:
        raise WikiPageNotFound(validated_path)
    if current.updated_at != expected_updated_at:
        raise WikiPageConflict(validated_path, current.updated_at)

    occurrences = current.content.count(old_text)
    if occurrences == 0:
        raise WikiEditTextNotFound()
    if occurrences > 1:
        raise WikiEditTextAmbiguous(occurrences)

    updated_content = current.content.replace(old_text, new_text, 1)
    validate_wiki_page_content(updated_content)
    result = await db.upsert_wiki_page(
        user_id,
        validated_path,
        updated_content,
        **scope_partition_kwargs,
        expected_updated_at=expected_updated_at,
        check_cas=True,
        maintenance_claim=maintenance_claim,
        history_op="edited",
        agent_id=agent_id,
    )
    page = await _require_saved_wiki_page(result, user_id, validated_path, scope_partition_kwargs)
    _invalidate_prompt_cache(user_id)
    return page


async def _conflict_error(
    user_id: str,
    path: str,
    scope_partition_kwargs: dict[str, str],
) -> WikiPageConflict | WikiPageNotFound:
    """Describe a lost CAS race by the page's current version, or as not found when it is gone by now."""
    db = await get_database()
    current = await db.get_wiki_page(user_id, path, **scope_partition_kwargs)
    if current is None:
        return WikiPageNotFound(path)
    return WikiPageConflict(path, current.updated_at)


async def _require_saved_wiki_page(
    result: tuple[WikiPageWriteStatus, WikiPageData | None],
    user_id: str,
    path: str,
    scope_partition_kwargs: dict[str, str],
) -> WikiPageData:
    write_status, page = result
    if write_status == "not_found":
        raise WikiPageNotFound(path)
    if write_status == "exists":
        raise WikiPageExists(path)
    if write_status == "conflict":
        raise await _conflict_error(user_id, path, scope_partition_kwargs)
    if write_status != "saved" or page is None:
        raise RuntimeError("wiki write completed without a page")
    return page


async def move_wiki_page(
    user_id: str,
    source_path: str,
    destination_path: str,
    *,
    expected_updated_at: datetime,
    partition: WikiScopePartition | None = None,
) -> WikiPageData:
    validated_source_path = validate_wiki_page_path(source_path)
    validated_destination_path = validate_wiki_page_path(destination_path)
    if validated_source_path == validated_destination_path:
        raise ValueError("destination_path must differ from source_path")

    db = await get_database()
    scope_partition_kwargs = _resolved_partition_kwargs(partition)
    move_status, page = await db.move_wiki_page(
        user_id,
        validated_source_path,
        validated_destination_path,
        **scope_partition_kwargs,
        expected_updated_at=expected_updated_at,
    )
    if move_status == "not_found":
        raise WikiPageNotFound(validated_source_path)
    if move_status == "conflict":
        raise await _conflict_error(user_id, validated_source_path, scope_partition_kwargs)
    if move_status == "collision":
        raise WikiPageMoveCollision(validated_destination_path)
    if move_status != "moved" or page is None:
        raise RuntimeError("wiki move completed without a page")
    _invalidate_prompt_cache(user_id)
    return page


async def delete_wiki_page(
    user_id: str,
    path: str,
    *,
    expected_updated_at: datetime,
    partition: WikiScopePartition | None = None,
    agent_id: str | None = None,
) -> None:
    """Delete a page, moving its content to the user's wiki trash."""
    if expected_updated_at is None:
        raise ValueError("expected_updated_at is required")

    validated_path = validate_wiki_page_path(path)
    db = await get_database()
    scope_partition_kwargs = _resolved_partition_kwargs(partition)
    delete_status = await db.delete_wiki_page(
        user_id,
        validated_path,
        expected_updated_at=expected_updated_at,
        **scope_partition_kwargs,
        agent_id=agent_id,
    )
    if delete_status == "conflict":
        raise await _conflict_error(user_id, validated_path, scope_partition_kwargs)
    if delete_status == "not_found":
        raise WikiPageNotFound(validated_path)
    if delete_status != "deleted":
        raise RuntimeError(f"unknown wiki delete status: {delete_status!r}")
    _invalidate_prompt_cache(user_id)
