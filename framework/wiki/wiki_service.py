"""Personal wiki service.

Wiki pages are user-owned markdown documents stored in ``wiki_pages``. They
hold synthesized, living knowledge; uploaded attachments remain the raw source
layer and do not need a wiki citation.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
import re
from typing import Annotated, Literal

from pydantic import AfterValidator, BeforeValidator

from framework.database.base import (
    WikiDirectorySummaryData,
    WikiPageData,
    WikiPageSummaryData,
    WikiPageWriteStatus,
    WikiTreeEntryData,
)
from framework.database.connection import get_database
from framework.database.wiki_store import WikiStore
from framework.execution.runtime_partition import PersonalScopePartition
from framework.logging.enhanced_logger import get_logger
from framework.memory.maintenance_progress import MaintenanceClaim, record_maintenance_application_in_session
from framework.utils.datetime_utils import as_utc_aware
from framework.utils.prompt_read_budget import prompt_database_read
from framework.utils.text_edits import replace_exact_text
from framework.wiki.cursors import MAX_WIKI_CURSOR_CHARS, decode_wiki_cursor, encode_wiki_cursor

MAX_WIKI_PATH_CHARS = 500
MAX_WIKI_PAGE_CHARS = 64_000
MAX_WIKI_SEARCH_QUERY_CHARS = 500
MAX_WIKI_SEARCH_MATCHES = 50
MAX_WIKI_SEARCH_LINE_CHARS = 300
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


class WikiPageConflict(RuntimeError):
    """Raised when a CAS-guarded wiki write would clobber a version the caller did not read."""

    def __init__(self, path: str, current_updated_at: datetime):
        super().__init__(f"wiki page {path!r} changed after it was read")
        self.path = path
        self.current_updated_at = current_updated_at


class WikiPageExists(RuntimeError):
    """Raised when a create (no CAS token) targets a path that already holds a page."""

    def __init__(self, path: str) -> None:
        super().__init__(f"wiki page {path!r} already exists")
        self.path = path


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


def validate_wiki_pagination(next_cursor: str | None, has_more: bool) -> None:
    """A continuing page carries a cursor; a final page carries none."""
    if has_more:
        if not isinstance(next_cursor, str) or not next_cursor:
            raise ValueError("next_cursor must be a non-empty string when has_more is true")
    elif next_cursor is not None:
        raise ValueError("next_cursor must be null when has_more is false")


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
        validate_wiki_pagination(self.next_cursor, self.has_more)
        coordinates = [(match.path, match.line_number) for match in self.matches]
        if len(coordinates) != len(set(coordinates)):
            raise ValueError("wiki search matches must have unique path and line_number coordinates")


@dataclass(frozen=True, slots=True)
class WikiTreePage:
    entries: list[WikiTreeEntryData]
    next_cursor: str | None
    has_more: bool

    def __post_init__(self) -> None:
        validate_wiki_pagination(self.next_cursor, self.has_more)


def validate_wiki_list_limit(limit: object) -> int:
    if type(limit) is not int:
        raise ValueError("limit must be an integer")
    if limit < 1:
        raise ValueError("limit must be at least 1")
    return limit


def validate_wiki_search_limit(limit: object) -> int:
    checked = validate_wiki_list_limit(limit)
    if checked > MAX_WIKI_SEARCH_MATCHES:
        raise ValueError(f"limit cannot exceed {MAX_WIKI_SEARCH_MATCHES}")
    return checked


def validate_wiki_cursor(cursor: object) -> str:
    """Check a cursor's shape; its content is checked by the listing it is passed to."""
    if not isinstance(cursor, str) or not cursor:
        raise ValueError("cursor must be a non-empty string")
    if len(cursor) > MAX_WIKI_CURSOR_CHARS:
        raise ValueError(f"cursor cannot exceed {MAX_WIKI_CURSOR_CHARS} characters")
    return cursor


def _validate_virtual_path(value: object, *, require_markdown: bool) -> str:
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


def validate_wiki_page_path(path: object) -> str:
    """Validate a markdown page path relative to the wiki root."""
    return _validate_virtual_path(path, require_markdown=True)


def validate_wiki_directory(directory: object) -> str:
    """Validate a directory path relative to the wiki root (no trailing ``/``)."""
    if not isinstance(directory, str):
        raise ValueError("directory must be a string")
    if not directory:
        raise ValueError("directory cannot be empty; omit it to address the wiki root")
    if directory.endswith("/"):
        raise ValueError("directory cannot end with '/'")
    if directory.endswith(".md"):
        raise ValueError("directory prefix must reference a directory, not a markdown page")
    return _validate_virtual_path(directory, require_markdown=False)


def _directory_prefix(directory: str | None) -> str:
    """The storage prefix of a listing: ``""`` for the wiki root, ``"<directory>/"`` otherwise."""
    return "" if directory is None else f"{validate_wiki_directory(directory)}/"


def validate_wiki_page_content(content: object) -> str:
    if not isinstance(content, str):
        raise ValueError("content must be a string")
    if not content.strip():
        raise ValueError("content is required")
    if "\x00" in content:
        raise ValueError("content cannot contain NUL")
    if len(content) > MAX_WIKI_PAGE_CHARS:
        raise ValueError(f"wiki pages cannot exceed {MAX_WIKI_PAGE_CHARS} characters")
    return content


def validate_wiki_search_query(query: object) -> str:
    if not isinstance(query, str) or not query:
        raise ValueError("query is required")
    if query != query.strip():
        raise ValueError("query cannot include leading or trailing whitespace")
    if len(query) > MAX_WIKI_SEARCH_QUERY_CHARS:
        raise ValueError(f"query cannot exceed {MAX_WIKI_SEARCH_QUERY_CHARS} characters")
    if "\n" in query or "\r" in query:
        raise ValueError("query must be a single line")
    if "\x00" in query:
        raise ValueError("query cannot contain NUL")
    return query


def validate_wiki_expected_updated_at(value: object) -> datetime:
    """Parse the ``updated_at`` token a wiki read returned into the aware UTC instant the page stores.

    load_wiki returns the UTC wall clock without an offset (``wiki_version_token``); the REST API returns the same
    instant ending in ``Z``. Both forms are accepted; an offset other than UTC is not.
    """
    if not isinstance(value, str) or not value:
        raise ValueError("expected_updated_at must be an ISO datetime string")
    if len(value) > MAX_WIKI_UPDATED_AT_CHARS:
        raise ValueError(f"expected_updated_at cannot exceed {MAX_WIKI_UPDATED_AT_CHARS} characters")
    if value != value.strip():
        raise ValueError("expected_updated_at cannot include leading or trailing whitespace")
    wall_clock = value.removesuffix("Z") if value.endswith("Z") else value.removesuffix("+00:00")
    if not _EXPECTED_UPDATED_AT_RE.fullmatch(wall_clock):
        raise ValueError("expected_updated_at must match the naive ISO timestamp returned by load_wiki")
    try:
        parsed = datetime.fromisoformat(wall_clock)
    except ValueError as exc:
        raise ValueError("expected_updated_at must match the naive ISO timestamp returned by load_wiki") from exc
    if parsed == datetime.max:  # noqa: DTZ901  # DATA-2: load_wiki returns naive timestamps by contract
        raise ValueError("expected_updated_at must be earlier than the maximum supported datetime")
    return parsed.replace(tzinfo=timezone.utc)


def wiki_version_token(updated_at: datetime) -> str:
    """The ``updated_at`` token load_wiki shows and write/edit/move take back: the UTC wall clock, no offset."""
    return as_utc_aware(updated_at).replace(tzinfo=None).isoformat()


WikiPagePath = Annotated[str, AfterValidator(validate_wiki_page_path)]
WikiPageContent = Annotated[str, AfterValidator(validate_wiki_page_content)]
WikiDirectory = Annotated[str, AfterValidator(validate_wiki_directory)]
WikiSearchQuery = Annotated[str, AfterValidator(validate_wiki_search_query)]
WikiExpectedUpdatedAt = Annotated[datetime, BeforeValidator(validate_wiki_expected_updated_at)]
WikiCursor = Annotated[str, AfterValidator(validate_wiki_cursor)]
WikiListLimit = Annotated[int, AfterValidator(validate_wiki_list_limit)]
WikiSearchLimit = Annotated[int, AfterValidator(validate_wiki_search_limit)]


def _bounded_line(text: str) -> str:
    if len(text) <= MAX_WIKI_SEARCH_LINE_CHARS:
        return text
    return f"{text[: MAX_WIKI_SEARCH_LINE_CHARS - 3]}..."


def _tree_cursor_position(
    cursor: str, *, prefix: str, user_id: str, partition: PersonalScopePartition
) -> tuple[str, str]:
    position = decode_wiki_cursor(
        validate_wiki_cursor(cursor), user_id=user_id, partition=partition, listing="tree", filters=(prefix,)
    )
    kind = position.get("kind")
    path = position.get("path")
    if set(position) != {"kind", "path"} or kind not in {"directory", "page"} or not isinstance(path, str):
        raise ValueError("cursor is invalid")
    try:
        if kind == "page":
            validate_wiki_page_path(path)
        else:
            validate_wiki_directory(path)
    except ValueError as exc:
        raise ValueError("cursor is invalid") from exc
    if not path.startswith(prefix) or "/" in path[len(prefix) :]:
        raise ValueError("cursor is invalid")
    return kind, path


def _search_cursor_position(
    cursor: str, *, query: str, prefix: str, user_id: str, partition: PersonalScopePartition
) -> tuple[str, int]:
    position = decode_wiki_cursor(
        validate_wiki_cursor(cursor), user_id=user_id, partition=partition, listing="search", filters=(query, prefix)
    )
    path = position.get("path")
    line_number = position.get("line_number")
    if set(position) != {"path", "line_number"} or type(line_number) is not int or line_number < 0:
        raise ValueError("cursor is invalid")
    try:
        return validate_wiki_page_path(path), line_number
    except ValueError as exc:
        raise ValueError("cursor is invalid") from exc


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


def invalidate_wiki_prompt_cache(user_id: str) -> None:
    from framework.prompts.block_registry import (  # noqa: PLC0415  # LAYER-1: cycle via framework.prompts.block_registry
        invalidate_user_prompt_block_cache,
    )

    invalidate_user_prompt_block_cache(user_id=user_id)


async def get_wiki_page(user_id: str, path: str, *, partition: PersonalScopePartition) -> WikiPageData | None:
    validated_path = validate_wiki_page_path(path)
    db = await get_database()
    return await WikiStore(db).get_wiki_page(user_id, validated_path, scope_partition_key=partition.scope_partition_key)


async def list_wiki_page_summaries(
    user_id: str,
    *,
    limit: int,
    partition: PersonalScopePartition,
) -> list[WikiPageSummaryData]:
    """List the first ``limit`` pages, root pages first, then by path."""
    validate_wiki_list_limit(limit)
    db = await get_database()
    async with prompt_database_read(db):
        return await WikiStore(db).list_wiki_page_summaries(
            user_id, limit=limit, scope_partition_key=partition.scope_partition_key
        )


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
    partition: PersonalScopePartition,
) -> list[WikiPageSummaryData]:
    """List only pages lexically related to the settled conversation."""
    validate_wiki_list_limit(limit)
    terms = select_wiki_curation_terms(conversation_text)
    if not terms:
        return []
    db = await get_database()
    return await WikiStore(db).list_relevant_wiki_page_summaries(
        user_id,
        terms=terms,
        limit=limit,
        scope_partition_key=partition.scope_partition_key,
    )


async def list_wiki_directory_summaries(
    user_id: str,
    *,
    limit: int,
    partition: PersonalScopePartition,
) -> list[WikiDirectorySummaryData]:
    validate_wiki_list_limit(limit)
    db = await get_database()
    async with prompt_database_read(db):
        return await WikiStore(db).list_wiki_directory_summaries(
            user_id, limit=limit, scope_partition_key=partition.scope_partition_key
        )


async def list_wiki_tree_page(
    user_id: str,
    *,
    directory: str | None = None,
    cursor: str | None = None,
    limit: int,
    partition: PersonalScopePartition,
) -> WikiTreePage:
    validate_wiki_list_limit(limit)
    prefix = _directory_prefix(directory)
    after = (
        _tree_cursor_position(cursor, prefix=prefix, user_id=user_id, partition=partition)
        if cursor is not None
        else None
    )
    db = await get_database()
    rows = await WikiStore(db).list_wiki_tree_entries(
        user_id,
        scope_partition_key=partition.scope_partition_key,
        prefix=prefix,
        after_kind=after[0] if after is not None else None,
        after_path=after[1] if after is not None else None,
        limit=limit + 1,
    )
    entries = rows[:limit]
    has_more = len(rows) > limit
    next_cursor = (
        encode_wiki_cursor(
            {"kind": entries[-1].kind, "path": entries[-1].path},
            user_id=user_id,
            partition=partition,
            listing="tree",
            filters=(prefix,),
        )
        if has_more
        else None
    )
    return WikiTreePage(entries=entries, next_cursor=next_cursor, has_more=has_more)


async def search_wiki(
    user_id: str,
    query: str,
    *,
    directory: str | None = None,
    limit: int,
    cursor: str | None = None,
    partition: PersonalScopePartition,
) -> WikiSearchPage:
    validated_query = validate_wiki_search_query(query)
    query_lower = validated_query.lower()
    validated_limit = validate_wiki_search_limit(limit)
    prefix = _directory_prefix(directory)
    after = (
        _search_cursor_position(cursor, query=validated_query, prefix=prefix, user_id=user_id, partition=partition)
        if cursor is not None
        else None
    )

    db = await get_database()
    candidates = await WikiStore(db).search_wiki_page_candidates(
        user_id,
        validated_query,
        scope_partition_key=partition.scope_partition_key,
        prefix=prefix,
        after_path=after[0] if after is not None else None,
        limit=validated_limit + 2,
    )
    matches: list[WikiSearchMatch] = []
    for page in candidates:
        for match in _page_search_matches(page, query_lower):
            if after is not None and match.path == after[0] and match.line_number <= after[1]:
                continue
            matches.append(match)
            if len(matches) > validated_limit:
                break
        if len(matches) > validated_limit:
            break

    has_more = len(matches) > validated_limit
    page_matches = matches[:validated_limit]
    next_cursor = (
        encode_wiki_cursor(
            {"path": page_matches[-1].path, "line_number": page_matches[-1].line_number},
            user_id=user_id,
            partition=partition,
            listing="search",
            filters=(validated_query, prefix),
        )
        if has_more
        else None
    )

    logger.info(
        "Wiki search completed",
        event="wiki_search",
        data={
            "owner_user_id": user_id,
            "query_length": len(validated_query),
            "directory_prefix": prefix,
            "candidate_pages": len(candidates),
            "result_count": len(page_matches),
            "limit": validated_limit,
            "has_cursor": after is not None,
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
    partition: PersonalScopePartition,
    agent_id: str | None = None,
) -> WikiPageData:
    """Create a page (no ``expected_updated_at``), or replace one, recording its prior content in the page history."""
    validated_path = validate_wiki_page_path(path)
    validated_content = validate_wiki_page_content(content)
    db = await get_database()
    result = await WikiStore(db).upsert_wiki_page(
        user_id,
        validated_path,
        validated_content,
        scope_partition_key=partition.scope_partition_key,
        expected_updated_at=expected_updated_at,
        on_saved=partial(record_maintenance_application_in_session, claim=maintenance_claim, outcome="wiki_updated")
        if maintenance_claim is not None
        else None,
        history_op="replaced",
        agent_id=agent_id,
    )
    page = await _require_saved_wiki_page(result, user_id, validated_path, partition)
    invalidate_wiki_prompt_cache(user_id)
    return page


async def edit_wiki_page(
    user_id: str,
    path: str,
    old_text: str,
    new_text: str,
    *,
    expected_updated_at: datetime,
    replace_all: bool = False,
    maintenance_claim: MaintenanceClaim | None = None,
    partition: PersonalScopePartition,
    agent_id: str | None = None,
) -> tuple[WikiPageData, int]:
    """Replace an exact passage, recording the page's prior content in its history.

    Returns the saved page and the number of replacements. ``old_text`` must occur exactly once unless
    ``replace_all`` is true.

    Raises:
        ExactTextNotFound: ``old_text`` does not occur in the page.
        ExactTextAmbiguous: ``old_text`` occurs more than once and ``replace_all`` is false.
    """
    validated_path = validate_wiki_page_path(path)
    db = await get_database()
    current = await WikiStore(db).get_wiki_page(
        user_id, validated_path, scope_partition_key=partition.scope_partition_key
    )
    if current is None:
        raise WikiPageNotFound(validated_path)
    if current.updated_at != expected_updated_at:
        raise WikiPageConflict(validated_path, current.updated_at)

    updated_content, replacements = replace_exact_text(current.content, old_text, new_text, replace_all=replace_all)
    validate_wiki_page_content(updated_content)
    result = await WikiStore(db).upsert_wiki_page(
        user_id,
        validated_path,
        updated_content,
        scope_partition_key=partition.scope_partition_key,
        expected_updated_at=expected_updated_at,
        on_saved=partial(record_maintenance_application_in_session, claim=maintenance_claim, outcome="wiki_updated")
        if maintenance_claim is not None
        else None,
        history_op="edited",
        agent_id=agent_id,
    )
    page = await _require_saved_wiki_page(result, user_id, validated_path, partition)
    invalidate_wiki_prompt_cache(user_id)
    return page, replacements


async def lost_write_race_error(
    user_id: str, path: str, partition: PersonalScopePartition
) -> WikiPageConflict | WikiPageNotFound:
    """Describe a lost CAS race by the page's current version, or as not found when it is gone by now."""
    db = await get_database()
    current = await WikiStore(db).get_wiki_page(user_id, path, scope_partition_key=partition.scope_partition_key)
    if current is None:
        return WikiPageNotFound(path)
    return WikiPageConflict(path, current.updated_at)


async def _require_saved_wiki_page(
    result: tuple[WikiPageWriteStatus, WikiPageData | None],
    user_id: str,
    path: str,
    partition: PersonalScopePartition,
) -> WikiPageData:
    write_status, page = result
    if write_status == "not_found":
        raise WikiPageNotFound(path)
    if write_status == "exists":
        raise WikiPageExists(path)
    if write_status == "conflict":
        raise await lost_write_race_error(user_id, path, partition)
    if write_status != "saved" or page is None:
        raise RuntimeError("wiki write completed without a page")
    return page


async def move_wiki_page(
    user_id: str,
    source_path: str,
    destination_path: str,
    *,
    expected_updated_at: datetime,
    partition: PersonalScopePartition,
    agent_id: str | None,
) -> WikiPageData:
    """Move a page and its replace/edit history to a free path; trash entries stay at the source path."""
    validated_source_path = validate_wiki_page_path(source_path)
    validated_destination_path = validate_wiki_page_path(destination_path)
    if validated_source_path == validated_destination_path:
        raise ValueError("destination_path must differ from source_path")

    db = await get_database()
    move_status, page = await WikiStore(db).move_wiki_page(
        user_id,
        validated_source_path,
        validated_destination_path,
        scope_partition_key=partition.scope_partition_key,
        expected_updated_at=expected_updated_at,
        agent_id=agent_id,
    )
    if move_status == "not_found":
        raise WikiPageNotFound(validated_source_path)
    if move_status == "conflict":
        raise await lost_write_race_error(user_id, validated_source_path, partition)
    if move_status == "collision":
        raise WikiPageMoveCollision(validated_destination_path)
    if move_status != "moved" or page is None:
        raise RuntimeError("wiki move completed without a page")
    invalidate_wiki_prompt_cache(user_id)
    return page


async def delete_wiki_page(
    user_id: str,
    path: str,
    *,
    expected_updated_at: datetime,
    partition: PersonalScopePartition,
    agent_id: str | None = None,
) -> None:
    """Delete a page, moving its content to the user's wiki trash."""
    validated_path = validate_wiki_page_path(path)
    db = await get_database()
    delete_status = await WikiStore(db).delete_wiki_page(
        user_id,
        validated_path,
        expected_updated_at=expected_updated_at,
        scope_partition_key=partition.scope_partition_key,
        agent_id=agent_id,
    )
    if delete_status == "conflict":
        raise await lost_write_race_error(user_id, validated_path, partition)
    if delete_status == "not_found":
        raise WikiPageNotFound(validated_path)
    if delete_status != "deleted":
        raise RuntimeError(f"unknown wiki delete status: {delete_status!r}")
    invalidate_wiki_prompt_cache(user_id)
