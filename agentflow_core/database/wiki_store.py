"""Wiki queries and transactional page history for personal and team (tenant-owned) wikis."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, cast
import uuid

from sqlalchemy import and_, case, delete, desc, func, or_, select, text, union_all, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.config.settings import WIKI_TEAM_EDIT_VERSIONS_PER_PAGE, WIKI_TEAM_VERSION_RETENTION_DAYS
from agentflow_core.database._postgresql_helpers import _escape_like_pattern, _validate_positive_query_limit
from agentflow_core.database.base import (
    WikiAuthorData,
    WikiDirectorySummaryData,
    WikiDirectoryTreeEntryData,
    WikiOwnerKind,
    WikiPageData,
    WikiPageDeleteStatus,
    WikiPageHistoryOp,
    WikiPageMoveStatus,
    WikiPageRestoreStatus,
    WikiPageSummaryData,
    WikiPageTreeEntryData,
    WikiPageVersionData,
    WikiPageVersionOp,
    WikiPageVersionSummaryData,
    WikiPageWriteStatus,
    WikiTreeEntryData,
)
from agentflow_core.database.migration_models import ConversationRun, WikiPage, WikiPageVersion
from agentflow_core.database.session_host import SessionHost
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.db_session import session_scope, write_scope
from agentflow_core.utils.validation import is_unpadded_str

logger = get_logger()

UNPARTITIONED_WIKI_SCOPE_PARTITION_KEY = "wiki:unpartitioned:v1"

# Page history and trash retention. Every recorded version (a deleted page, or the prior content of a replace or
# edit) expires WIKI_PAGE_VERSION_RETENTION_DAYS after it was recorded; the wiki_page_version_reaper scheduled job
# purges it. Replace/edit versions are also capped at WIKI_PAGE_EDIT_VERSIONS_PER_PAGE per page inside the writing
# transaction, so a page rewritten in a loop cannot grow its history between purges. Both bound how long content the
# user removed stays stored, and the user-facing copy ("restore it from Wiki > Trash for 30 days") names the window.
WIKI_PAGE_VERSION_RETENTION_DAYS = 30
WIKI_PAGE_EDIT_VERSIONS_PER_PAGE = 5
_WIKI_PAGE_EDIT_OPS = ("replaced", "edited")

# The owner id of every team (``owner_kind='tenant'``) row. Each tenant has its own database, so one sentinel names
# the tenant; user principal ids start with ``afp:`` and never equal it.
TEAM_WIKI_OWNER_ID = "tenant"
# Full-text search reads at most this many ranked matches (offset plus page) for one query.
# The line breaks str.splitlines() honours, so full-text line numbers match substring search and page reads.
_LINE_BREAK_PATTERN = "\\r\\n|[\\n\\r\\v\\f\\u001c\\u001d\\u001e\\u0085\\u2028\\u2029]"


def wiki_version_retention_days(owner_kind: WikiOwnerKind) -> int:
    """How long history and trash entries of one owner kind stay restorable."""
    return WIKI_TEAM_VERSION_RETENTION_DAYS if _owner_kind(owner_kind) == "tenant" else WIKI_PAGE_VERSION_RETENTION_DAYS


def wiki_edit_versions_per_page(owner_kind: WikiOwnerKind) -> int:
    """How many replace/edit versions one page of this owner kind keeps."""
    return WIKI_TEAM_EDIT_VERSIONS_PER_PAGE if _owner_kind(owner_kind) == "tenant" else WIKI_PAGE_EDIT_VERSIONS_PER_PAGE


def _owner_kind(owner_kind: object) -> WikiOwnerKind:
    if owner_kind not in ("user", "tenant"):
        raise ValueError(f"owner_kind must be 'user' or 'tenant', got {owner_kind!r}")
    return cast(WikiOwnerKind, owner_kind)


def _storage_owner(owner_kind: WikiOwnerKind, owner_user_id: str, scope_partition_key: str | None) -> str:
    """Validate the owner of a call and return its storage partition key.

    Team rows always use the team owner id and the unpartitioned namespace: the team wiki belongs to the tenant,
    not to one runtime scope.
    """
    if _owner_kind(owner_kind) == "tenant":
        if owner_user_id != TEAM_WIKI_OWNER_ID or scope_partition_key is not None:
            raise ValueError("team wiki rows use the team owner id and no scope partition")
    elif not isinstance(owner_user_id, str) or not owner_user_id or owner_user_id == TEAM_WIKI_OWNER_ID:
        raise ValueError("owner_user_id must be a user principal id")
    return _wiki_storage_partition_key(scope_partition_key)


def _author_values(author: WikiAuthorData | None) -> dict[str, str | None]:
    if author is None:
        return {"author_kind": None, "author_id": None, "author_run_id": None}
    return {"author_kind": author.kind, "author_id": author.id, "author_run_id": author.run_id}


def _row_author(row: Any) -> WikiAuthorData | None:
    if row.author_kind is None:
        return None
    return WikiAuthorData(kind=row.author_kind, id=row.author_id, run_id=row.author_run_id)


def _wiki_storage_partition_key(scope_partition_key: str | None) -> str:
    """Map an absent runtime partition to the explicit legacy namespace."""
    if scope_partition_key is None:
        return UNPARTITIONED_WIKI_SCOPE_PARTITION_KEY
    if not isinstance(scope_partition_key, str) or not scope_partition_key or not is_unpadded_str(scope_partition_key):
        raise ValueError("scope_partition_key must be an exact non-empty string")
    return scope_partition_key


def _wiki_public_partition_key(scope_partition_key: str) -> str | None:
    if scope_partition_key == UNPARTITIONED_WIKI_SCOPE_PARTITION_KEY:
        return None
    return scope_partition_key


def _next_wiki_updated_at(previous_updated_at: datetime) -> datetime:
    """Return a CAS token strictly newer than the token it replaces."""
    try:
        return max(utc_now_aware(), previous_updated_at + timedelta(microseconds=1))
    except OverflowError as exc:
        raise ValueError("updated_at must be earlier than the maximum supported datetime") from exc


def _log_wiki_db_error(operation: str, error: SQLAlchemyError) -> None:
    logger.error(
        f"Wiki {operation} failed",
        event="wiki_db_error",
        data={"operation": operation, "error_type": type(error).__name__, "message": redact_text(str(error))},
    )


def _record_wiki_page_version(
    session: AsyncSession,
    row: WikiPage,
    op: WikiPageVersionOp,
    agent_id: str | None,
) -> None:
    """Stage the page's current content, with its author, as a version in the caller's transaction."""
    session.add(
        WikiPageVersion(
            owner_kind=row.owner_kind,
            owner_user_id=row.owner_user_id,
            scope_partition_key=row.scope_partition_key,
            path=row.path,
            content=row.content,
            created_at=row.created_at,
            updated_at=row.updated_at,
            op=op,
            agent_id=agent_id,
            author_kind=row.author_kind,
            author_id=row.author_id,
            author_run_id=row.author_run_id,
        )
    )


def _set_page_author(row: WikiPage, author: WikiAuthorData | None) -> None:
    for column, value in _author_values(author).items():
        setattr(row, column, value)


async def _prune_wiki_page_edit_versions(session: AsyncSession, row: WikiPage) -> None:
    """Keep only the newest replace/edit versions of one page, in the caller's transaction."""
    await session.flush()
    page_edit_versions = (
        WikiPageVersion.owner_kind == row.owner_kind,
        WikiPageVersion.owner_user_id == row.owner_user_id,
        WikiPageVersion.scope_partition_key == row.scope_partition_key,
        WikiPageVersion.path == row.path,
        WikiPageVersion.op.in_(_WIKI_PAGE_EDIT_OPS),
    )
    newest = (
        select(WikiPageVersion.id)
        .where(*page_edit_versions)
        .order_by(WikiPageVersion.recorded_at.desc(), WikiPageVersion.id.desc())
        .limit(wiki_edit_versions_per_page(cast(WikiOwnerKind, row.owner_kind)))
    )
    await session.execute(
        delete(WikiPageVersion)
        .where(*page_edit_versions, WikiPageVersion.id.not_in(newest))
        .execution_options(synchronize_session=False)
    )


def _wiki_page_version_summary(row: Any) -> WikiPageVersionSummaryData:
    return WikiPageVersionSummaryData(
        id=str(row.id),
        path=row.path,
        op=row.op,
        size_chars=int(row.size_chars),
        created_at=row.created_at,
        updated_at=row.updated_at,
        recorded_at=row.recorded_at,
        agent_id=row.agent_id,
        author=_row_author(row),
    )


_WIKI_PAGE_SUMMARY_COLUMNS = (
    WikiPage.owner_kind,
    WikiPage.owner_user_id,
    WikiPage.scope_partition_key,
    WikiPage.path,
    func.char_length(WikiPage.content).label("size_chars"),
    WikiPage.created_at,
    WikiPage.updated_at,
)


def _wiki_page_summary(row: Any) -> WikiPageSummaryData:
    return WikiPageSummaryData(
        owner_kind=row.owner_kind,
        owner_user_id=row.owner_user_id,
        scope_partition_key=_wiki_public_partition_key(row.scope_partition_key),
        path=row.path,
        size_chars=int(row.size_chars),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


@dataclass(frozen=True, slots=True)
class WikiFulltextMatchRow:
    """One ranked full-text match: a page line, or the page path (``line_number`` 0)."""

    path: str
    line_number: int
    text: str
    page_rank: float
    row_order: int
    """The match's position within its page's matches (1 first): with ``page_rank`` and ``path``, the keyset."""


@dataclass(frozen=True, slots=True)
class WikiFulltextKey:
    """The keyset position of the last returned full-text match; the next page starts after it."""

    page_rank: float
    path: str
    row_order: int


@dataclass(frozen=True, slots=True)
class WikiStore:
    db: SessionHost

    async def get_wiki_page(
        self,
        owner_user_id: str,
        path: str,
        *,
        scope_partition_key: str | None,
        owner_kind: WikiOwnerKind = "user",
        session: AsyncSession | None = None,
    ) -> WikiPageData | None:
        """Get a user-owned wiki page by path."""
        try:
            async with session_scope(self.db, session) as scoped:
                storage_partition_key = _storage_owner(owner_kind, owner_user_id, scope_partition_key)
                stmt = select(WikiPage).where(
                    WikiPage.owner_kind == owner_kind,
                    WikiPage.owner_user_id == owner_user_id,
                    WikiPage.scope_partition_key == storage_partition_key,
                    WikiPage.path == path,
                )
                result = await scoped.execute(stmt)
                row = result.scalar_one_or_none()
                return self._wiki_page_to_data(row) if row else None
        except SQLAlchemyError as e:
            _log_wiki_db_error("get_page", e)
            raise

    async def list_wiki_page_summaries(
        self,
        owner_user_id: str,
        *,
        scope_partition_key: str | None,
        owner_kind: WikiOwnerKind = "user",
        limit: int,
        session: AsyncSession | None = None,
    ) -> list[WikiPageSummaryData]:
        """List lightweight wiki page metadata, root pages first, then by path."""
        limit = _validate_positive_query_limit("list_wiki_page_summaries", limit)
        try:
            async with session_scope(self.db, session) as scoped:
                storage_partition_key = _storage_owner(owner_kind, owner_user_id, scope_partition_key)
                result = await scoped.execute(
                    select(*_WIKI_PAGE_SUMMARY_COLUMNS)
                    .where(
                        WikiPage.owner_kind == owner_kind,
                        WikiPage.owner_user_id == owner_user_id,
                        WikiPage.scope_partition_key == storage_partition_key,
                    )
                    .order_by(case((WikiPage.path.like("%/%"), 1), else_=0), WikiPage.path)
                    .limit(limit)
                )
                return [_wiki_page_summary(row) for row in result.all()]
        except SQLAlchemyError as e:
            _log_wiki_db_error("list_page_summaries", e)
            raise

    async def list_relevant_wiki_page_summaries(
        self,
        owner_user_id: str,
        *,
        scope_partition_key: str | None,
        owner_kind: WikiOwnerKind = "user",
        terms: list[str],
        limit: int,
        session: AsyncSession | None = None,
    ) -> list[WikiPageSummaryData]:
        """Rank lightweight Wiki page metadata by path and content term overlap."""
        limit = _validate_positive_query_limit("list_relevant_wiki_page_summaries", limit)
        if not terms or any(not isinstance(term, str) or not term or term != term.strip() for term in terms):
            raise ValueError("list_relevant_wiki_page_summaries: terms must contain non-empty strings")

        try:
            storage_partition_key = _storage_owner(owner_kind, owner_user_id, scope_partition_key)
            path_matches = []
            content_matches = []
            rank = None
            for term in terms:
                pattern = f"%{_escape_like_pattern(term)}%"
                path_match = WikiPage.path.ilike(pattern, escape="\\")
                content_match = WikiPage.content.ilike(pattern, escape="\\")
                path_matches.append(path_match)
                content_matches.append(content_match)
                term_rank = case((path_match, 4), else_=0) + case((content_match, 1), else_=0)
                rank = term_rank if rank is None else rank + term_rank
            assert rank is not None  # The validated terms sequence is nonempty.

            async with session_scope(self.db, session) as scoped:
                result = await scoped.execute(
                    select(*_WIKI_PAGE_SUMMARY_COLUMNS)
                    .where(
                        WikiPage.owner_kind == owner_kind,
                        WikiPage.owner_user_id == owner_user_id,
                        WikiPage.scope_partition_key == storage_partition_key,
                        or_(*path_matches, *content_matches),
                    )
                    .order_by(desc(rank), WikiPage.updated_at.desc(), WikiPage.path)
                    .limit(limit)
                )
                return [_wiki_page_summary(row) for row in result.all()]
        except SQLAlchemyError as e:
            _log_wiki_db_error("rank_page_summaries", e)
            raise

    async def list_wiki_directory_summaries(
        self,
        owner_user_id: str,
        *,
        scope_partition_key: str | None,
        owner_kind: WikiOwnerKind = "user",
        limit: int,
        session: AsyncSession | None = None,
    ) -> list[WikiDirectorySummaryData]:
        """List top-level wiki directory page counts."""
        limit = _validate_positive_query_limit("list_wiki_directory_summaries", limit)
        try:
            async with session_scope(self.db, session) as scoped:
                storage_partition_key = _storage_owner(owner_kind, owner_user_id, scope_partition_key)
                directory = func.split_part(WikiPage.path, "/", 1).label("name")
                result = await scoped.execute(
                    select(directory, func.count(WikiPage.path).label("page_count"))
                    .where(
                        WikiPage.owner_kind == owner_kind,
                        WikiPage.owner_user_id == owner_user_id,
                        WikiPage.scope_partition_key == storage_partition_key,
                        WikiPage.path.like("%/%"),
                    )
                    .group_by(directory)
                    .order_by(directory)
                    .limit(limit)
                )
                return [
                    WikiDirectorySummaryData(name=str(name), page_count=int(page_count))
                    for name, page_count in result.all()
                ]
        except SQLAlchemyError as e:
            _log_wiki_db_error("list_directory_summaries", e)
            raise

    async def list_wiki_tree_entries(
        self,
        owner_user_id: str,
        *,
        scope_partition_key: str | None,
        owner_kind: WikiOwnerKind = "user",
        prefix: str = "",
        after_kind: str | None = None,
        after_path: str | None = None,
        limit: int,
        session: AsyncSession | None = None,
    ) -> list[WikiTreeEntryData]:
        """List immediate child directories and pages under a wiki prefix."""
        limit = _validate_positive_query_limit("list_wiki_tree_entries", limit)
        try:
            async with session_scope(self.db, session) as scoped:
                storage_partition_key = _storage_owner(owner_kind, owner_user_id, scope_partition_key)
                if prefix:
                    escaped_prefix = f"{_escape_like_pattern(prefix)}%"
                    relative_path = func.substr(WikiPage.path, len(prefix) + 1)
                    prefix_filter = WikiPage.path.like(escaped_prefix, escape="\\")
                    directory_filter = and_(prefix_filter, relative_path.like("%/%"))
                    page_filter = and_(prefix_filter, relative_path.not_like("%/%"))
                else:
                    relative_path = WikiPage.path
                    directory_filter = WikiPage.path.like("%/%")
                    page_filter = WikiPage.path.not_like("%/%")

                entries: list[WikiTreeEntryData] = []
                if after_kind != "page":
                    directory_name = func.split_part(relative_path, "/", 1).label("name")
                    directory_stmt = (
                        select(directory_name, func.count(WikiPage.path).label("page_count"))
                        .where(
                            WikiPage.owner_kind == owner_kind,
                            WikiPage.owner_user_id == owner_user_id,
                            WikiPage.scope_partition_key == storage_partition_key,
                            directory_filter,
                        )
                        .group_by(directory_name)
                        .order_by(directory_name)
                    )
                    if after_kind == "directory" and after_path is not None:
                        directory_stmt = directory_stmt.where(directory_name > after_path.removeprefix(prefix))
                    directory_result = await scoped.execute(directory_stmt.limit(limit))
                    entries.extend(
                        WikiDirectoryTreeEntryData(
                            path=f"{prefix}{name}",
                            page_count=int(page_count),
                        )
                        for name, page_count in directory_result.all()
                    )

                page_stmt = (
                    select(*_WIKI_PAGE_SUMMARY_COLUMNS)
                    .where(
                        WikiPage.owner_kind == owner_kind,
                        WikiPage.owner_user_id == owner_user_id,
                        WikiPage.scope_partition_key == storage_partition_key,
                        page_filter,
                    )
                    .order_by(WikiPage.path)
                )
                if after_kind == "page" and after_path is not None:
                    page_stmt = page_stmt.where(WikiPage.path > after_path)
                page_result = await scoped.execute(page_stmt.limit(limit))
                entries.extend(
                    WikiPageTreeEntryData(
                        path=summary.path,
                        size_chars=summary.size_chars,
                        created_at=summary.created_at,
                        updated_at=summary.updated_at,
                    )
                    for summary in map(_wiki_page_summary, page_result.all())
                )

                entries.sort(key=lambda entry: (entry.kind != "directory", entry.path))
                return entries[:limit]
        except SQLAlchemyError as e:
            _log_wiki_db_error("list_tree_entries", e)
            raise

    async def search_wiki_page_candidates(
        self,
        owner_user_id: str,
        query: str,
        *,
        scope_partition_key: str | None,
        owner_kind: WikiOwnerKind = "user",
        prefix: str = "",
        after_path: str | None = None,
        limit: int,
        session: AsyncSession | None = None,
    ) -> list[WikiPageData]:
        """Return wiki pages whose path or content contains ``query`` case-insensitively."""
        limit = _validate_positive_query_limit("search_wiki_page_candidates", limit)
        if not isinstance(query, str) or not query:
            raise ValueError("search_wiki_page_candidates: query must be a non-empty string")
        if query != query.strip():
            raise ValueError("search_wiki_page_candidates: query cannot include leading or trailing whitespace")
        if after_path is not None and (
            not isinstance(after_path, str) or not after_path or after_path != after_path.strip()
        ):
            raise ValueError("search_wiki_page_candidates: after_path must be an exact non-empty string")
        try:
            storage_partition_key = _storage_owner(owner_kind, owner_user_id, scope_partition_key)
            pattern = f"%{_escape_like_pattern(query)}%"
            async with session_scope(self.db, session) as scoped:
                stmt = (
                    select(WikiPage)
                    .where(
                        WikiPage.owner_kind == owner_kind,
                        WikiPage.owner_user_id == owner_user_id,
                        WikiPage.scope_partition_key == storage_partition_key,
                    )
                    .where(
                        or_(
                            WikiPage.path.ilike(pattern, escape="\\"),
                            WikiPage.content.ilike(pattern, escape="\\"),
                        )
                    )
                    .order_by(WikiPage.path)
                    .limit(limit)
                )
                if prefix:
                    stmt = stmt.where(WikiPage.path.like(f"{_escape_like_pattern(prefix)}%", escape="\\"))
                if after_path:
                    stmt = stmt.where(WikiPage.path >= after_path)
                result = await scoped.execute(stmt)
                return [self._wiki_page_to_data(row) for row in result.scalars().all()]
        except SQLAlchemyError as e:
            _log_wiki_db_error("search_pages", e)
            raise

    async def search_wiki_fulltext_matches(
        self,
        owner_user_id: str,
        query: str,
        *,
        scope_partition_key: str | None,
        owner_kind: WikiOwnerKind = "user",
        prefix: str = "",
        after: WikiFulltextKey | None,
        limit: int,
        session: AsyncSession | None = None,
    ) -> list[WikiFulltextMatchRow]:
        """Rank pages with ``websearch_to_tsquery`` over the GIN-indexed ``search_tsvector`` and return their lines.

        One statement, paged by the keyset ``(page_rank DESC, path, row_order)``. Pages are ranked by ``ts_rank_cd``
        (``english`` configuration); within a page a path row (``line_number`` 0) comes first when the path holds a
        query word or no single line does, then the lines holding the most query words. Only the ``limit + 2`` best
        pages from the cursor on are split into lines: each yields at least one match, and the cursor's own page may
        have none left.
        """
        limit = _validate_positive_query_limit("search_wiki_fulltext_matches", limit)
        if not isinstance(query, str) or not query or query != query.strip():
            raise ValueError("search_wiki_fulltext_matches: query must be an exact non-empty string")
        storage_partition_key = _storage_owner(owner_kind, owner_user_id, scope_partition_key)
        statement = text(
            """
            WITH q AS (
                SELECT websearch_to_tsquery('english', :query) AS query,
                       tsvector_to_array(to_tsvector('english', :query)) AS lexemes
            ),
            ranked_pages AS (
                SELECT page.path, page.content, ts_rank_cd(page.search_tsvector, q.query) AS page_rank,
                       tsvector_to_array(to_tsvector('english', translate(page.path, '/._-', '    ')))
                           && q.lexemes AS path_hit
                FROM wiki_pages AS page CROSS JOIN q
                WHERE page.owner_kind = :owner_kind
                  AND page.owner_user_id = :owner_user_id
                  AND page.scope_partition_key = :scope_partition_key
                  AND page.path LIKE :prefix ESCAPE '\\'
                  AND page.search_tsvector @@ q.query
                  AND (
                      CAST(:after_path AS text) IS NULL
                      OR ts_rank_cd(page.search_tsvector, q.query) < CAST(:after_rank AS real)
                      OR (
                          ts_rank_cd(page.search_tsvector, q.query) = CAST(:after_rank AS real)
                          AND page.path >= CAST(:after_path AS text)
                      )
                  )
                ORDER BY page_rank DESC, page.path
                LIMIT :page_limit
            ),
            lines AS (
                SELECT ranked_pages.path, ranked_pages.page_rank, line.line_number::int AS line_number, line.line_text,
                       cardinality(ARRAY(
                           SELECT unnest(tsvector_to_array(to_tsvector('english', line.line_text)))
                           INTERSECT SELECT unnest(q.lexemes)
                       )) AS hits
                FROM ranked_pages CROSS JOIN q
                CROSS JOIN LATERAL regexp_split_to_table(ranked_pages.content, :line_break)
                    WITH ORDINALITY AS line(line_text, line_number)
            ),
            matches AS (
                SELECT path, page_rank, line_number, line_text, hits FROM lines WHERE hits > 0
                UNION ALL
                SELECT ranked_pages.path, ranked_pages.page_rank, 0, ranked_pages.path, 0
                FROM ranked_pages
                WHERE ranked_pages.path_hit
                   OR NOT EXISTS (SELECT 1 FROM lines WHERE lines.path = ranked_pages.path AND lines.hits > 0)
            ),
            ordered AS (
                SELECT path, page_rank, line_number, line_text,
                       row_number() OVER (
                           PARTITION BY path ORDER BY line_number = 0 DESC, hits DESC, line_number
                       )::int AS row_order
                FROM matches
            )
            SELECT path, line_number, line_text, page_rank, row_order FROM ordered
            WHERE CAST(:after_path AS text) IS NULL
               OR page_rank < CAST(:after_rank AS real)
               OR (page_rank = CAST(:after_rank AS real) AND path > CAST(:after_path AS text))
               OR (
                   page_rank = CAST(:after_rank AS real)
                   AND path = CAST(:after_path AS text)
                   AND row_order > :after_row
               )
            ORDER BY page_rank DESC, path, row_order
            LIMIT :limit
            """
        )
        try:
            async with session_scope(self.db, session) as scoped:
                result = await scoped.execute(
                    statement,
                    {
                        "query": query,
                        "owner_kind": owner_kind,
                        "owner_user_id": owner_user_id,
                        "scope_partition_key": storage_partition_key,
                        "prefix": f"{_escape_like_pattern(prefix)}%",
                        "after_rank": after.page_rank if after is not None else None,
                        "after_path": after.path if after is not None else None,
                        "after_row": after.row_order if after is not None else 0,
                        "page_limit": limit + 2,
                        "line_break": _LINE_BREAK_PATTERN,
                        "limit": limit,
                    },
                )
                return [
                    WikiFulltextMatchRow(
                        path=row.path,
                        line_number=int(row.line_number),
                        text=row.line_text,
                        page_rank=float(row.page_rank),
                        row_order=int(row.row_order),
                    )
                    for row in result.all()
                ]
        except SQLAlchemyError as e:
            _log_wiki_db_error("fulltext_search_pages", e)
            raise

    async def upsert_wiki_page(
        self,
        owner_user_id: str,
        path: str,
        content: str,
        *,
        scope_partition_key: str | None,
        owner_kind: WikiOwnerKind = "user",
        expected_updated_at: datetime | None,
        on_saved: Callable[[AsyncSession], Awaitable[None]] | None,
        history_op: WikiPageHistoryOp,
        agent_id: str | None,
        author: WikiAuthorData | None = None,
        session: AsyncSession | None = None,
    ) -> tuple[WikiPageWriteStatus, WikiPageData | None]:
        """Create a wiki page (``expected_updated_at=None``) or replace it guarded by ``updated_at`` CAS.

        Updating an existing page records its prior content as a ``history_op`` version in the same transaction.
        """
        try:
            async with write_scope(self.db, session) as session:
                storage_partition_key = _storage_owner(owner_kind, owner_user_id, scope_partition_key)
                stmt = (
                    select(WikiPage)
                    .where(
                        WikiPage.owner_kind == owner_kind,
                        WikiPage.owner_user_id == owner_user_id,
                        WikiPage.scope_partition_key == storage_partition_key,
                        WikiPage.path == path,
                    )
                    .with_for_update()
                )
                result = await session.execute(stmt)
                row = result.scalar_one_or_none()

                if row is None and expected_updated_at is not None:
                    return "not_found", None
                if row is not None and expected_updated_at is None:
                    return "exists", None
                if row is not None and row.updated_at != expected_updated_at:
                    return "conflict", None

                if row:
                    _record_wiki_page_version(session, row, history_op, agent_id)
                    await _prune_wiki_page_edit_versions(session, row)
                    row.content = content
                    row.updated_at = _next_wiki_updated_at(row.updated_at)
                    _set_page_author(row, author)
                else:
                    now = utc_now_aware()
                    row = WikiPage(
                        owner_kind=owner_kind,
                        owner_user_id=owner_user_id,
                        scope_partition_key=storage_partition_key,
                        path=path,
                        content=content,
                        created_at=now,
                        updated_at=now,
                        **_author_values(author),
                    )
                    session.add(row)

                if on_saved is not None:
                    await on_saved(session)

                return "saved", self._wiki_page_to_data(row)
        except IntegrityError:
            if expected_updated_at is None:
                return "exists", None
            raise
        except SQLAlchemyError as e:
            _log_wiki_db_error("upsert_page", e)
            raise

    async def delete_wiki_page(
        self,
        owner_user_id: str,
        path: str,
        *,
        scope_partition_key: str | None,
        owner_kind: WikiOwnerKind = "user",
        expected_updated_at: datetime,
        agent_id: str | None,
        session: AsyncSession | None = None,
    ) -> WikiPageDeleteStatus:
        """Delete a wiki page guarded by ``updated_at`` CAS, moving its content to the trash in the same transaction."""
        try:
            async with write_scope(self.db, session) as session:
                storage_partition_key = _storage_owner(owner_kind, owner_user_id, scope_partition_key)
                stmt = (
                    select(WikiPage)
                    .where(
                        WikiPage.owner_kind == owner_kind,
                        WikiPage.owner_user_id == owner_user_id,
                        WikiPage.scope_partition_key == storage_partition_key,
                        WikiPage.path == path,
                    )
                    .with_for_update()
                )
                result = await session.execute(stmt)
                row = result.scalar_one_or_none()
                if row is None:
                    return "not_found"
                if row.updated_at != expected_updated_at:
                    return "conflict"

                _record_wiki_page_version(session, row, "deleted", agent_id)
                await session.delete(row)
                return "deleted"
        except SQLAlchemyError as e:
            _log_wiki_db_error("delete_page", e)
            raise

    async def move_wiki_page(
        self,
        owner_user_id: str,
        source_path: str,
        destination_path: str,
        *,
        scope_partition_key: str | None,
        owner_kind: WikiOwnerKind = "user",
        expected_updated_at: datetime,
        agent_id: str | None,
        session: AsyncSession | None = None,
    ) -> tuple[WikiPageMoveStatus, WikiPageData | None]:
        """Move a page guarded by ``updated_at`` CAS to a free path, carrying its replace/edit versions along.

        Trash entries at the source path belong to earlier pages there and stay. The moved history keeps the per-page
        cap of replace/edit versions.
        """
        try:
            async with write_scope(self.db, session) as session:
                storage_partition_key = _storage_owner(owner_kind, owner_user_id, scope_partition_key)
                row = (
                    await session.execute(
                        select(WikiPage)
                        .where(
                            WikiPage.owner_kind == owner_kind,
                            WikiPage.owner_user_id == owner_user_id,
                            WikiPage.scope_partition_key == storage_partition_key,
                            WikiPage.path == source_path,
                        )
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if row is None:
                    return "not_found", None
                if row.updated_at != expected_updated_at:
                    return "conflict", None
                destination_taken = await session.scalar(
                    select(WikiPage.path).where(
                        WikiPage.owner_kind == owner_kind,
                        WikiPage.owner_user_id == owner_user_id,
                        WikiPage.scope_partition_key == storage_partition_key,
                        WikiPage.path == destination_path,
                    )
                )
                if destination_taken is not None:
                    return "collision", None

                row.path = destination_path
                row.updated_at = _next_wiki_updated_at(row.updated_at)
                # AsyncSession.execute erases CursorResult for non-returning DML.
                moved_versions = await session.execute(
                    update(WikiPageVersion)
                    .where(
                        WikiPageVersion.owner_kind == owner_kind,
                        WikiPageVersion.owner_user_id == owner_user_id,
                        WikiPageVersion.scope_partition_key == storage_partition_key,
                        WikiPageVersion.path == source_path,
                        WikiPageVersion.op.in_(_WIKI_PAGE_EDIT_OPS),
                    )
                    .values(path=destination_path)
                    .execution_options(synchronize_session=False)
                )
                await _prune_wiki_page_edit_versions(session, row)
            logger.info(
                "Wiki page moved",
                event="wiki_page_moved",
                data={
                    "agent_id": agent_id,
                    "moved_versions": int(cast(CursorResult[Any], moved_versions).rowcount),
                },
            )
            return "moved", self._wiki_page_to_data(row)
        except IntegrityError:
            return "collision", None
        except SQLAlchemyError as e:
            _log_wiki_db_error("move_page", e)
            raise

    async def list_wiki_page_versions(
        self,
        owner_user_id: str,
        *,
        scope_partition_key: str | None,
        owner_kind: WikiOwnerKind = "user",
        path: str | None,
        deleted_only: bool,
        before: tuple[datetime, str] | None,
        limit: int,
        session: AsyncSession | None = None,
    ) -> list[WikiPageVersionSummaryData]:
        """List one user's recorded versions in one partition, newest first.

        ``path`` narrows to one page's history; ``deleted_only`` narrows to the trash. ``before`` is the exclusive
        ``(recorded_at, id)`` keyset position of the previous page's last entry.
        """
        limit = _validate_positive_query_limit("list_wiki_page_versions", limit)
        storage_partition_key = _storage_owner(owner_kind, owner_user_id, scope_partition_key)
        stmt = (
            select(
                WikiPageVersion.id,
                WikiPageVersion.path,
                WikiPageVersion.op,
                func.char_length(WikiPageVersion.content).label("size_chars"),
                WikiPageVersion.created_at,
                WikiPageVersion.updated_at,
                WikiPageVersion.recorded_at,
                WikiPageVersion.agent_id,
                WikiPageVersion.author_kind,
                WikiPageVersion.author_id,
                WikiPageVersion.author_run_id,
            )
            .where(
                WikiPageVersion.owner_kind == owner_kind,
                WikiPageVersion.owner_user_id == owner_user_id,
                WikiPageVersion.scope_partition_key == storage_partition_key,
                WikiPageVersion.recorded_at > func.now() - timedelta(days=wiki_version_retention_days(owner_kind)),
            )
            .order_by(WikiPageVersion.recorded_at.desc(), WikiPageVersion.id.desc())
            .limit(limit)
        )
        if path is not None:
            stmt = stmt.where(WikiPageVersion.path == path)
        if deleted_only:
            stmt = stmt.where(WikiPageVersion.op == "deleted")
        if before is not None:
            before_recorded_at, before_id = before
            stmt = stmt.where(
                or_(
                    WikiPageVersion.recorded_at < before_recorded_at,
                    and_(
                        WikiPageVersion.recorded_at == before_recorded_at,
                        WikiPageVersion.id < uuid.UUID(before_id),
                    ),
                )
            )
        async with session_scope(self.db, session) as scoped:
            result = await scoped.execute(stmt)
            return [_wiki_page_version_summary(row) for row in result.all()]

    async def get_run_conversation_ids(
        self, run_ids: list[str], *, session: AsyncSession | None = None
    ) -> dict[str, str]:
        """Map the root call ids of recorded wiki author runs to their conversations, in one statement.

        ``conversation_runs.root_call_id`` is unique (``uq_conversation_runs_root_call_id``), so each id maps to at
        most one conversation; an id with no run (expired, or not a conversation turn) is simply absent.
        """
        unique_ids = list(dict.fromkeys(run_ids))
        if not unique_ids:
            return {}
        async with session_scope(self.db, session) as scoped:
            result = await scoped.execute(
                select(ConversationRun.root_call_id, ConversationRun.conversation_id).where(
                    ConversationRun.root_call_id.in_(unique_ids)
                )
            )
            return {row.root_call_id: row.conversation_id for row in result.all()}

    async def get_wiki_citation_content(
        self,
        owner_user_id: str,
        path: str,
        updated_at: datetime,
        *,
        scope_partition_key: str | None,
        owner_kind: WikiOwnerKind = "user",
        session: AsyncSession | None = None,
    ) -> str | None:
        """Resolve a read revision in one snapshot, bounded to one current/history result.

        Digest verification happens in the service. Expiry is enforced even if the
        physical reaper is delayed; pruning remains authoritative for older edits.
        """
        partition = _storage_owner(owner_kind, owner_user_id, scope_partition_key)
        current = select(WikiPage.content).where(
            WikiPage.owner_kind == owner_kind,
            WikiPage.owner_user_id == owner_user_id,
            WikiPage.scope_partition_key == partition,
            WikiPage.path == path,
            WikiPage.updated_at == updated_at,
        )
        historical = select(WikiPageVersion.content).where(
            WikiPageVersion.owner_kind == owner_kind,
            WikiPageVersion.owner_user_id == owner_user_id,
            WikiPageVersion.scope_partition_key == partition,
            WikiPageVersion.path == path,
            WikiPageVersion.updated_at == updated_at,
            WikiPageVersion.recorded_at > func.now() - timedelta(days=wiki_version_retention_days(owner_kind)),
        )
        async with session_scope(self.db, session) as scoped:
            return await scoped.scalar(union_all(current, historical).limit(1))

    async def get_wiki_page_version(
        self,
        owner_user_id: str,
        version_id: str,
        *,
        scope_partition_key: str | None,
        owner_kind: WikiOwnerKind = "user",
        session: AsyncSession | None = None,
    ) -> WikiPageVersionData | None:
        """Get one recorded version, only when it belongs to this user and partition."""
        storage_partition_key = _storage_owner(owner_kind, owner_user_id, scope_partition_key)
        async with session_scope(self.db, session) as scoped:
            result = await scoped.execute(
                select(WikiPageVersion).where(
                    WikiPageVersion.id == uuid.UUID(version_id),
                    WikiPageVersion.owner_kind == owner_kind,
                    WikiPageVersion.owner_user_id == owner_user_id,
                    WikiPageVersion.scope_partition_key == storage_partition_key,
                    WikiPageVersion.recorded_at > func.now() - timedelta(days=wiki_version_retention_days(owner_kind)),
                )
            )
            row = result.scalar_one_or_none()
            if row is None:
                return None
            return WikiPageVersionData(
                id=str(row.id),
                path=row.path,
                op=row.op,
                size_chars=len(row.content),
                content=row.content,
                created_at=row.created_at,
                updated_at=row.updated_at,
                recorded_at=row.recorded_at,
                agent_id=row.agent_id,
                author=_row_author(row),
            )

    async def restore_wiki_page_version(
        self,
        owner_user_id: str,
        version_id: str,
        *,
        scope_partition_key: str | None,
        owner_kind: WikiOwnerKind = "user",
        expected_updated_at: datetime | None,
        author: WikiAuthorData | None = None,
        session: AsyncSession | None = None,
    ) -> tuple[WikiPageRestoreStatus, WikiPageData | None]:
        """Restore a recorded version to its path in one transaction.

        ``expected_updated_at=None`` restores only into an empty path (``exists`` otherwise) and keeps the version's
        ``created_at``. A timestamp restores over the live page only when it is still that version (``conflict`` or
        ``not_found`` otherwise), first recording the live content as a ``replaced`` version so the restore is itself
        undoable. A restored trash entry leaves the trash; replace/edit versions stay in the history.
        """
        try:
            storage_partition_key = _storage_owner(owner_kind, owner_user_id, scope_partition_key)
            async with write_scope(self.db, session) as session:
                version_result = await session.execute(
                    select(WikiPageVersion)
                    .where(
                        WikiPageVersion.id == uuid.UUID(version_id),
                        WikiPageVersion.owner_kind == owner_kind,
                        WikiPageVersion.owner_user_id == owner_user_id,
                        WikiPageVersion.scope_partition_key == storage_partition_key,
                        WikiPageVersion.recorded_at
                        > func.now() - timedelta(days=wiki_version_retention_days(owner_kind)),
                    )
                    .with_for_update()
                )
                version = version_result.scalar_one_or_none()
                if version is None:
                    return "version_not_found", None
                page_result = await session.execute(
                    select(WikiPage)
                    .where(
                        WikiPage.owner_kind == owner_kind,
                        WikiPage.owner_user_id == owner_user_id,
                        WikiPage.scope_partition_key == storage_partition_key,
                        WikiPage.path == version.path,
                    )
                    .with_for_update()
                )
                row = page_result.scalar_one_or_none()
                if expected_updated_at is None:
                    if row is not None:
                        return "exists", None
                    row = WikiPage(
                        owner_kind=owner_kind,
                        owner_user_id=owner_user_id,
                        scope_partition_key=storage_partition_key,
                        path=version.path,
                        content=version.content,
                        created_at=version.created_at,
                        updated_at=_next_wiki_updated_at(version.updated_at),
                        **_author_values(author),
                    )
                    session.add(row)
                else:
                    if row is None:
                        return "not_found", None
                    if row.updated_at != expected_updated_at:
                        return "conflict", None
                    _record_wiki_page_version(session, row, "replaced", None)
                    await _prune_wiki_page_edit_versions(session, row)
                    row.content = version.content
                    row.updated_at = _next_wiki_updated_at(row.updated_at)
                    _set_page_author(row, author)
                if version.op == "deleted":
                    await session.delete(version)
                return "restored", self._wiki_page_to_data(row)
        except IntegrityError:
            if expected_updated_at is None:
                return "exists", None
            raise

    async def purge_expired_wiki_page_versions(
        self,
        *,
        retention_days: int,
        team_retention_days: int = WIKI_TEAM_VERSION_RETENTION_DAYS,
        session: AsyncSession | None = None,
    ) -> int:
        """Delete personal versions older than ``retention_days`` and team versions older than
        ``team_retention_days``; returns the number deleted."""
        for name, days in (("retention_days", retention_days), ("team_retention_days", team_retention_days)):
            if type(days) is not int or days <= 0:
                raise ValueError(f"{name} must be a positive integer, got {days!r}")
        try:
            async with write_scope(self.db, session) as session:
                result = await session.execute(
                    delete(WikiPageVersion)
                    .where(
                        or_(
                            and_(
                                WikiPageVersion.owner_kind == "user",
                                WikiPageVersion.recorded_at < func.now() - timedelta(days=retention_days),
                            ),
                            and_(
                                WikiPageVersion.owner_kind == "tenant",
                                WikiPageVersion.recorded_at < func.now() - timedelta(days=team_retention_days),
                            ),
                        )
                    )
                    .execution_options(synchronize_session=False)
                )
                return int(cast(CursorResult[Any], result).rowcount)
        except SQLAlchemyError as e:
            _log_wiki_db_error("purge_page_versions", e)
            raise

    def _wiki_page_to_data(self, row: WikiPage) -> WikiPageData:
        return WikiPageData(
            owner_kind=_owner_kind(row.owner_kind),
            owner_user_id=row.owner_user_id,
            scope_partition_key=_wiki_public_partition_key(row.scope_partition_key),
            path=row.path,
            content=row.content,
            created_at=row.created_at,
            updated_at=row.updated_at,
            author=_row_author(row),
        )
