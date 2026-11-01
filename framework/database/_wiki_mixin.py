# pyright: reportCallIssue=false, reportArgumentType=false
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
import uuid

from sqlalchemy import and_, case, delete, desc, func, literal, or_, select, true, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database._postgresql_helpers import _escape_like_pattern, _validate_positive_query_limit
from framework.database.base import (
    WikiDirectorySummaryData,
    WikiDirectoryTreeEntryData,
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
from framework.database.migration_models import WikiPage, WikiPageVersion
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.utils.datetime_utils import utc_now_naive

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


def _wiki_storage_partition_key(scope_partition_key: str | None) -> str:
    """Map an absent runtime partition to the explicit legacy namespace."""
    if scope_partition_key is None:
        return UNPARTITIONED_WIKI_SCOPE_PARTITION_KEY
    if (
        not isinstance(scope_partition_key, str)
        or not scope_partition_key
        or scope_partition_key != scope_partition_key.strip()
    ):
        raise ValueError("scope_partition_key must be an exact non-empty string")
    return scope_partition_key


def _wiki_public_partition_key(scope_partition_key: str) -> str | None:
    if scope_partition_key == UNPARTITIONED_WIKI_SCOPE_PARTITION_KEY:
        return None
    return scope_partition_key


def _next_wiki_updated_at(previous_updated_at: datetime) -> datetime:
    """Return a CAS token strictly newer than the token it replaces."""
    try:
        return max(utc_now_naive(), previous_updated_at + timedelta(microseconds=1))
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
    """Stage the page's current content as a version in the caller's transaction, before it is changed."""
    session.add(
        WikiPageVersion(
            owner_user_id=row.owner_user_id,
            scope_partition_key=row.scope_partition_key,
            path=row.path,
            content=row.content,
            created_at=row.created_at,
            updated_at=row.updated_at,
            op=op,
            agent_id=agent_id,
        )
    )


async def _prune_wiki_page_edit_versions(session: AsyncSession, row: WikiPage) -> None:
    """Keep only the newest replace/edit versions of one page, in the caller's transaction."""
    await session.flush()
    page_edit_versions = (
        WikiPageVersion.owner_user_id == row.owner_user_id,
        WikiPageVersion.scope_partition_key == row.scope_partition_key,
        WikiPageVersion.path == row.path,
        WikiPageVersion.op.in_(_WIKI_PAGE_EDIT_OPS),
    )
    newest = (
        select(WikiPageVersion.id)
        .where(*page_edit_versions)
        .order_by(WikiPageVersion.recorded_at.desc(), WikiPageVersion.id.desc())
        .limit(WIKI_PAGE_EDIT_VERSIONS_PER_PAGE)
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
    )


class _WikiMixin:
    async def get_wiki_page(
        self,
        owner_user_id: str,
        path: str,
        *,
        scope_partition_key: str | None = None,
    ) -> WikiPageData | None:
        """Get a user-owned wiki page by path."""
        try:
            async with self.async_session_factory() as session:
                storage_partition_key = _wiki_storage_partition_key(scope_partition_key)
                stmt = select(WikiPage).where(
                    WikiPage.owner_user_id == owner_user_id,
                    WikiPage.scope_partition_key == storage_partition_key,
                    WikiPage.path == path,
                )
                result = await session.execute(stmt)
                row = result.scalar_one_or_none()
                return self._wiki_page_to_data(row) if row else None
        except SQLAlchemyError as e:
            _log_wiki_db_error("get_page", e)
            raise

    async def count_wiki_pages(self, owner_user_id: str, *, scope_partition_key: str | None = None) -> int:
        """Count wiki pages owned by a user."""
        try:
            async with self.async_session_factory() as session:
                storage_partition_key = _wiki_storage_partition_key(scope_partition_key)
                count = await session.scalar(
                    select(func.count())
                    .select_from(WikiPage)
                    .where(
                        WikiPage.owner_user_id == owner_user_id,
                        WikiPage.scope_partition_key == storage_partition_key,
                    )
                )
                return int(count or 0)
        except SQLAlchemyError as e:
            _log_wiki_db_error("count_pages", e)
            raise

    async def list_wiki_page_summaries(
        self,
        owner_user_id: str,
        *,
        scope_partition_key: str | None = None,
        prefix: str = "",
        after_path: str | None = None,
        limit: int,
    ) -> list[WikiPageSummaryData]:
        """List lightweight wiki page metadata, optionally narrowed by path prefix."""
        limit = _validate_positive_query_limit("list_wiki_page_summaries", limit)
        try:
            async with self.async_session_factory() as session:
                storage_partition_key = _wiki_storage_partition_key(scope_partition_key)
                root_first = case((WikiPage.path.like("%/%"), 1), else_=0)
                stmt = (
                    select(
                        WikiPage.owner_user_id,
                        WikiPage.scope_partition_key,
                        WikiPage.path,
                        func.char_length(WikiPage.content).label("size_chars"),
                        WikiPage.created_at,
                        WikiPage.updated_at,
                    )
                    .where(
                        WikiPage.owner_user_id == owner_user_id,
                        WikiPage.scope_partition_key == storage_partition_key,
                    )
                    .order_by(root_first, WikiPage.path)
                )
                if prefix:
                    stmt = stmt.where(WikiPage.path.like(f"{_escape_like_pattern(prefix)}%", escape="\\"))
                if after_path is not None:
                    after_root_first = 1 if "/" in after_path else 0
                    stmt = stmt.where(
                        or_(
                            root_first > after_root_first,
                            and_(root_first == after_root_first, WikiPage.path > after_path),
                        )
                    )
                stmt = stmt.limit(limit)
                result = await session.execute(stmt)
                return [
                    WikiPageSummaryData(
                        owner_user_id=row_owner_user_id,
                        scope_partition_key=_wiki_public_partition_key(row_scope_partition_key),
                        path=path,
                        size_chars=int(size_chars),
                        created_at=created_at,
                        updated_at=updated_at,
                    )
                    for (
                        row_owner_user_id,
                        row_scope_partition_key,
                        path,
                        size_chars,
                        created_at,
                        updated_at,
                    ) in result.all()
                ]
        except SQLAlchemyError as e:
            _log_wiki_db_error("list_page_summaries", e)
            raise

    async def list_relevant_wiki_page_summaries(
        self,
        owner_user_id: str,
        *,
        scope_partition_key: str | None = None,
        terms: list[str],
        limit: int,
    ) -> list[WikiPageSummaryData]:
        """Rank lightweight Wiki page metadata by path and content term overlap."""
        limit = _validate_positive_query_limit("list_relevant_wiki_page_summaries", limit)
        if not terms or any(not isinstance(term, str) or not term or term != term.strip() for term in terms):
            raise ValueError("list_relevant_wiki_page_summaries: terms must contain non-empty strings")

        try:
            storage_partition_key = _wiki_storage_partition_key(scope_partition_key)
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

            async with self.async_session_factory() as session:
                result = await session.execute(
                    select(
                        WikiPage.owner_user_id,
                        WikiPage.scope_partition_key,
                        WikiPage.path,
                        func.char_length(WikiPage.content).label("size_chars"),
                        WikiPage.created_at,
                        WikiPage.updated_at,
                    )
                    .where(
                        WikiPage.owner_user_id == owner_user_id,
                        WikiPage.scope_partition_key == storage_partition_key,
                        or_(*path_matches, *content_matches),
                    )
                    .order_by(desc(rank), WikiPage.updated_at.desc(), WikiPage.path)
                    .limit(limit)
                )
                return [
                    WikiPageSummaryData(
                        owner_user_id=row_owner_user_id,
                        scope_partition_key=_wiki_public_partition_key(row_scope_partition_key),
                        path=path,
                        size_chars=int(size_chars),
                        created_at=created_at,
                        updated_at=updated_at,
                    )
                    for (
                        row_owner_user_id,
                        row_scope_partition_key,
                        path,
                        size_chars,
                        created_at,
                        updated_at,
                    ) in result.all()
                ]
        except SQLAlchemyError as e:
            _log_wiki_db_error("rank_page_summaries", e)
            raise

    async def list_wiki_directory_summaries(
        self,
        owner_user_id: str,
        *,
        scope_partition_key: str | None = None,
        limit: int,
    ) -> list[WikiDirectorySummaryData]:
        """List top-level wiki directory page counts."""
        limit = _validate_positive_query_limit("list_wiki_directory_summaries", limit)
        try:
            async with self.async_session_factory() as session:
                storage_partition_key = _wiki_storage_partition_key(scope_partition_key)
                directory = func.split_part(WikiPage.path, "/", 1).label("name")
                result = await session.execute(
                    select(directory, func.count(WikiPage.path).label("page_count"))
                    .where(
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
        scope_partition_key: str | None = None,
        prefix: str = "",
        after_kind: str | None = None,
        after_path: str | None = None,
        limit: int,
    ) -> list[WikiTreeEntryData]:
        """List immediate child directories and pages under a wiki prefix."""
        limit = _validate_positive_query_limit("list_wiki_tree_entries", limit)
        try:
            async with self.async_session_factory() as session:
                storage_partition_key = _wiki_storage_partition_key(scope_partition_key)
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
                            WikiPage.owner_user_id == owner_user_id,
                            WikiPage.scope_partition_key == storage_partition_key,
                            directory_filter,
                        )
                        .group_by(directory_name)
                        .order_by(directory_name)
                    )
                    if after_kind == "directory" and after_path is not None:
                        directory_stmt = directory_stmt.where(directory_name > after_path.removeprefix(prefix))
                    directory_result = await session.execute(directory_stmt.limit(limit))
                    entries.extend(
                        WikiDirectoryTreeEntryData(
                            path=f"{prefix}{name}",
                            page_count=int(page_count),
                        )
                        for name, page_count in directory_result.all()
                    )

                page_stmt = (
                    select(
                        WikiPage.owner_user_id,
                        WikiPage.scope_partition_key,
                        WikiPage.path,
                        func.char_length(WikiPage.content).label("size_chars"),
                        WikiPage.created_at,
                        WikiPage.updated_at,
                    )
                    .where(
                        WikiPage.owner_user_id == owner_user_id,
                        WikiPage.scope_partition_key == storage_partition_key,
                        page_filter,
                    )
                    .order_by(WikiPage.path)
                )
                if after_kind == "page" and after_path is not None:
                    page_stmt = page_stmt.where(WikiPage.path > after_path)
                page_result = await session.execute(page_stmt.limit(limit))
                entries.extend(
                    WikiPageTreeEntryData(
                        path=path,
                        size_chars=int(size_chars),
                        created_at=created_at,
                        updated_at=updated_at,
                    )
                    for _, _, path, size_chars, created_at, updated_at in page_result.all()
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
        scope_partition_key: str | None = None,
        prefix: str = "",
        after_path: str | None = None,
        limit: int,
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
            storage_partition_key = _wiki_storage_partition_key(scope_partition_key)
            pattern = f"%{_escape_like_pattern(query)}%"
            async with self.async_session_factory() as session:
                stmt = (
                    select(WikiPage)
                    .where(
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
                result = await session.execute(stmt)
                return [self._wiki_page_to_data(row) for row in result.scalars().all()]
        except SQLAlchemyError as e:
            _log_wiki_db_error("search_pages", e)
            raise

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
        history_op: WikiPageHistoryOp = "replaced",
        agent_id: str | None = None,
    ) -> tuple[WikiPageWriteStatus, WikiPageData | None]:
        """Create or update a wiki page, optionally guarded by ``updated_at`` CAS.

        Updating an existing page records its prior content as a ``history_op`` version in the same transaction.
        """
        try:
            async with self.async_session_factory() as session:
                storage_partition_key = _wiki_storage_partition_key(scope_partition_key)
                stmt = (
                    select(WikiPage)
                    .where(
                        WikiPage.owner_user_id == owner_user_id,
                        WikiPage.scope_partition_key == storage_partition_key,
                        WikiPage.path == path,
                    )
                    .with_for_update()
                )
                result = await session.execute(stmt)
                row = result.scalar_one_or_none()

                if check_cas:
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
                else:
                    now = utc_now_naive()
                    row = WikiPage(
                        owner_user_id=owner_user_id,
                        scope_partition_key=storage_partition_key,
                        path=path,
                        content=content,
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(row)

                if maintenance_claim is not None:
                    from framework.memory.maintenance_progress import record_maintenance_application_in_session

                    await record_maintenance_application_in_session(session, maintenance_claim, outcome="wiki_updated")

                await session.commit()
                return "saved", self._wiki_page_to_data(row)
        except IntegrityError:
            if check_cas and expected_updated_at is None:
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
        scope_partition_key: str | None = None,
        expected_updated_at: datetime,
        agent_id: str | None = None,
    ) -> WikiPageDeleteStatus:
        """Delete a wiki page guarded by ``updated_at`` CAS, moving its content to the trash in the same transaction."""
        try:
            async with self.async_session_factory() as session:
                storage_partition_key = _wiki_storage_partition_key(scope_partition_key)
                stmt = (
                    select(WikiPage)
                    .where(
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
                await session.commit()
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
        scope_partition_key: str | None = None,
        expected_updated_at: datetime,
    ) -> tuple[WikiPageMoveStatus, WikiPageData | None]:
        """Atomically move a user-owned wiki page with source CAS and destination exclusion."""
        try:
            moved_at = _next_wiki_updated_at(expected_updated_at)
        except ValueError as exc:
            raise ValueError("expected_updated_at must be earlier than the maximum supported datetime") from exc
        storage_partition_key = _wiki_storage_partition_key(scope_partition_key)
        source = (
            select(WikiPage.updated_at)
            .where(
                WikiPage.owner_user_id == owner_user_id,
                WikiPage.scope_partition_key == storage_partition_key,
                WikiPage.path == source_path,
            )
            .cte("wiki_move_source")
        )
        destination = (
            select(WikiPage.path)
            .where(
                WikiPage.owner_user_id == owner_user_id,
                WikiPage.scope_partition_key == storage_partition_key,
                WikiPage.path == destination_path,
            )
            .cte("wiki_move_destination")
        )
        moved = (
            update(WikiPage)
            .where(
                WikiPage.owner_user_id == owner_user_id,
                WikiPage.scope_partition_key == storage_partition_key,
                WikiPage.path == source_path,
                WikiPage.updated_at == expected_updated_at,
                ~select(destination.c.path).exists(),
            )
            .values(path=destination_path, updated_at=moved_at)
            .returning(
                WikiPage.owner_user_id,
                WikiPage.scope_partition_key,
                WikiPage.path,
                WikiPage.content,
                WikiPage.created_at,
                WikiPage.updated_at,
            )
            .cte("wiki_move_result")
        )
        sentinel = select(literal(1).label("value")).cte("wiki_move_sentinel")
        status_expression = case(
            (select(moved.c.path).exists(), literal("moved")),
            (~select(source.c.updated_at).exists(), literal("not_found")),
            (
                select(source.c.updated_at).where(source.c.updated_at != expected_updated_at).exists(),
                literal("conflict"),
            ),
            (select(destination.c.path).exists(), literal("collision")),
            else_=literal("conflict"),
        )
        statement = (
            select(
                status_expression.label("status"),
                moved.c.owner_user_id,
                moved.c.scope_partition_key,
                moved.c.path,
                moved.c.content,
                moved.c.created_at,
                moved.c.updated_at,
            )
            .select_from(sentinel)
            .outerjoin(moved, true())
        )

        try:
            async with self.async_session_factory() as session:
                result = await session.execute(statement)
                row = result.one()
                await session.commit()
        except IntegrityError:
            return "collision", None
        except SQLAlchemyError as e:
            _log_wiki_db_error("move_page", e)
            raise

        status = row.status
        if status == "moved":
            if any(
                value is None
                for value in (
                    row.owner_user_id,
                    row.scope_partition_key,
                    row.path,
                    row.content,
                    row.created_at,
                    row.updated_at,
                )
            ):
                raise RuntimeError("wiki move returned incomplete page data")
            return (
                "moved",
                WikiPageData(
                    owner_user_id=row.owner_user_id,
                    scope_partition_key=_wiki_public_partition_key(row.scope_partition_key),
                    path=row.path,
                    content=row.content,
                    created_at=row.created_at,
                    updated_at=row.updated_at,
                ),
            )
        if status == "not_found":
            return "not_found", None
        if status == "conflict":
            return "conflict", None
        if status == "collision":
            return "collision", None
        raise RuntimeError(f"wiki move returned unsupported status: {status}")

    async def list_wiki_page_versions(
        self,
        owner_user_id: str,
        *,
        scope_partition_key: str | None = None,
        path: str | None,
        deleted_only: bool,
        before: tuple[datetime, str] | None,
        limit: int,
    ) -> list[WikiPageVersionSummaryData]:
        """List one user's recorded versions in one partition, newest first.

        ``path`` narrows to one page's history; ``deleted_only`` narrows to the trash. ``before`` is the exclusive
        ``(recorded_at, id)`` keyset position of the previous page's last entry.
        """
        limit = _validate_positive_query_limit("list_wiki_page_versions", limit)
        try:
            storage_partition_key = _wiki_storage_partition_key(scope_partition_key)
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
                )
                .where(
                    WikiPageVersion.owner_user_id == owner_user_id,
                    WikiPageVersion.scope_partition_key == storage_partition_key,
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
            async with self.async_session_factory() as session:
                result = await session.execute(stmt)
                return [_wiki_page_version_summary(row) for row in result.all()]
        except SQLAlchemyError as e:
            _log_wiki_db_error("list_page_versions", e)
            raise

    async def get_wiki_page_version(
        self,
        owner_user_id: str,
        version_id: str,
        *,
        scope_partition_key: str | None = None,
    ) -> WikiPageVersionData | None:
        """Get one recorded version, only when it belongs to this user and partition."""
        try:
            storage_partition_key = _wiki_storage_partition_key(scope_partition_key)
            async with self.async_session_factory() as session:
                result = await session.execute(
                    select(WikiPageVersion).where(
                        WikiPageVersion.id == uuid.UUID(version_id),
                        WikiPageVersion.owner_user_id == owner_user_id,
                        WikiPageVersion.scope_partition_key == storage_partition_key,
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
                )
        except SQLAlchemyError as e:
            _log_wiki_db_error("get_page_version", e)
            raise

    async def restore_wiki_page_version(
        self,
        owner_user_id: str,
        version_id: str,
        *,
        scope_partition_key: str | None = None,
        expected_updated_at: datetime | None,
    ) -> tuple[WikiPageRestoreStatus, WikiPageData | None]:
        """Restore a recorded version to its path in one transaction.

        ``expected_updated_at=None`` restores only into an empty path (``exists`` otherwise) and keeps the version's
        ``created_at``. A timestamp restores over the live page only when it is still that version (``conflict`` or
        ``not_found`` otherwise), first recording the live content as a ``replaced`` version so the restore is itself
        undoable. A restored trash entry leaves the trash; replace/edit versions stay in the history.
        """
        try:
            storage_partition_key = _wiki_storage_partition_key(scope_partition_key)
            async with self.async_session_factory() as session:
                version_result = await session.execute(
                    select(WikiPageVersion)
                    .where(
                        WikiPageVersion.id == uuid.UUID(version_id),
                        WikiPageVersion.owner_user_id == owner_user_id,
                        WikiPageVersion.scope_partition_key == storage_partition_key,
                    )
                    .with_for_update()
                )
                version = version_result.scalar_one_or_none()
                if version is None:
                    return "version_not_found", None
                page_result = await session.execute(
                    select(WikiPage)
                    .where(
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
                        owner_user_id=owner_user_id,
                        scope_partition_key=storage_partition_key,
                        path=version.path,
                        content=version.content,
                        created_at=version.created_at,
                        updated_at=_next_wiki_updated_at(version.updated_at),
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
                if version.op == "deleted":
                    await session.delete(version)
                await session.commit()
                return "restored", self._wiki_page_to_data(row)
        except IntegrityError:
            if expected_updated_at is None:
                return "exists", None
            raise
        except SQLAlchemyError as e:
            _log_wiki_db_error("restore_page_version", e)
            raise

    async def purge_expired_wiki_page_versions(self, *, retention_days: int) -> int:
        """Delete every recorded version older than ``retention_days``; returns the number deleted."""
        if type(retention_days) is not int or retention_days <= 0:
            raise ValueError(f"retention_days must be a positive integer, got {retention_days!r}")
        try:
            async with self.async_session_factory() as session:
                result = await session.execute(
                    delete(WikiPageVersion)
                    .where(WikiPageVersion.recorded_at < func.now() - timedelta(days=retention_days))
                    .execution_options(synchronize_session=False)
                )
                await session.commit()
                return int(result.rowcount)
        except SQLAlchemyError as e:
            _log_wiki_db_error("purge_page_versions", e)
            raise

    def _wiki_page_to_data(self, row: WikiPage) -> WikiPageData:
        return WikiPageData(
            owner_user_id=row.owner_user_id,
            scope_partition_key=_wiki_public_partition_key(row.scope_partition_key),
            path=row.path,
            content=row.content,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )
