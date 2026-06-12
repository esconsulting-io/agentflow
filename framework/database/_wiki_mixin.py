# pyright: reportCallIssue=false, reportArgumentType=false
from __future__ import annotations

from datetime import datetime

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from framework.database._postgresql_helpers import _escape_like_pattern, _validate_positive_query_limit
from framework.database.base import WikiDirectorySummaryData, WikiPageData, WikiPageSummaryData, WikiTreeEntryData
from framework.database.migration_models import WikiPage
from framework.logging.enhanced_logger import get_logger
from framework.utils.datetime_utils import utc_now_naive

logger = get_logger()


class _WikiMixin:
    async def get_wiki_page(self, owner_user_id: str, path: str) -> WikiPageData | None:
        """Get a user-owned wiki page by path."""
        try:
            async with self.async_session_factory() as session:
                stmt = select(WikiPage).where(WikiPage.owner_user_id == owner_user_id, WikiPage.path == path)
                result = await session.execute(stmt)
                row = result.scalar_one_or_none()
                return self._wiki_page_to_data(row) if row else None
        except SQLAlchemyError as e:
            logger.error(f"Failed to get wiki page {path} for {owner_user_id}: {e}")
            raise

    async def count_wiki_pages(self, owner_user_id: str) -> int:
        """Count wiki pages owned by a user."""
        try:
            async with self.async_session_factory() as session:
                count = await session.scalar(
                    select(func.count()).select_from(WikiPage).where(WikiPage.owner_user_id == owner_user_id)
                )
                return int(count or 0)
        except SQLAlchemyError as e:
            logger.error(f"Failed to count wiki pages for {owner_user_id}: {e}")
            raise

    async def list_wiki_page_summaries(
        self,
        owner_user_id: str,
        *,
        prefix: str | None = None,
        limit: int,
    ) -> list[WikiPageSummaryData]:
        """List lightweight wiki page metadata, optionally narrowed by path prefix."""
        limit = _validate_positive_query_limit("list_wiki_page_summaries", limit)
        try:
            async with self.async_session_factory() as session:
                root_first = case((WikiPage.path.like("%/%"), 1), else_=0)
                stmt = (
                    select(
                        WikiPage.owner_user_id,
                        WikiPage.path,
                        func.char_length(WikiPage.content).label("size_chars"),
                        WikiPage.created_at,
                        WikiPage.updated_at,
                    )
                    .where(WikiPage.owner_user_id == owner_user_id)
                    .order_by(root_first, WikiPage.path)
                )
                if prefix:
                    stmt = stmt.where(WikiPage.path.like(f"{_escape_like_pattern(prefix)}%", escape="\\"))
                stmt = stmt.limit(limit)
                result = await session.execute(stmt)
                return [
                    WikiPageSummaryData(
                        owner_user_id=row_owner_user_id,
                        path=path,
                        size_chars=int(size_chars or 0),
                        created_at=created_at,
                        updated_at=updated_at,
                    )
                    for row_owner_user_id, path, size_chars, created_at, updated_at in result.all()
                ]
        except SQLAlchemyError as e:
            logger.error(f"Failed to list wiki page summaries for {owner_user_id}: {e}")
            raise

    async def list_wiki_directory_summaries(
        self,
        owner_user_id: str,
        *,
        limit: int,
    ) -> list[WikiDirectorySummaryData]:
        """List top-level wiki directory page counts."""
        limit = _validate_positive_query_limit("list_wiki_directory_summaries", limit)
        try:
            async with self.async_session_factory() as session:
                directory = func.split_part(WikiPage.path, "/", 1).label("name")
                result = await session.execute(
                    select(directory, func.count(WikiPage.path).label("page_count"))
                    .where(WikiPage.owner_user_id == owner_user_id, WikiPage.path.like("%/%"))
                    .group_by(directory)
                    .order_by(directory)
                    .limit(limit)
                )
                return [
                    WikiDirectorySummaryData(name=str(name), page_count=int(page_count))
                    for name, page_count in result.all()
                ]
        except SQLAlchemyError as e:
            logger.error(f"Failed to list wiki directory summaries for {owner_user_id}: {e}")
            raise

    async def list_wiki_tree_entries(
        self,
        owner_user_id: str,
        *,
        prefix: str | None = None,
        limit: int,
    ) -> list[WikiTreeEntryData]:
        """List immediate child directories and pages under a wiki prefix."""
        limit = _validate_positive_query_limit("list_wiki_tree_entries", limit)
        prefix = prefix or ""
        try:
            async with self.async_session_factory() as session:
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

                directory_name = func.split_part(relative_path, "/", 1).label("name")
                directory_result = await session.execute(
                    select(directory_name, func.count(WikiPage.path).label("page_count"))
                    .where(WikiPage.owner_user_id == owner_user_id, directory_filter)
                    .group_by(directory_name)
                    .order_by(directory_name)
                    .limit(limit)
                )
                entries = [
                    WikiTreeEntryData(
                        kind="directory",
                        path=f"{prefix}{name}",
                        page_count=int(page_count),
                    )
                    for name, page_count in directory_result.all()
                ]

                page_result = await session.execute(
                    select(
                        WikiPage.owner_user_id,
                        WikiPage.path,
                        func.char_length(WikiPage.content).label("size_chars"),
                        WikiPage.created_at,
                        WikiPage.updated_at,
                    )
                    .where(WikiPage.owner_user_id == owner_user_id, page_filter)
                    .order_by(WikiPage.path)
                    .limit(limit)
                )
                entries.extend(
                    WikiTreeEntryData(
                        kind="page",
                        path=path,
                        size_chars=int(size_chars or 0),
                        created_at=created_at,
                        updated_at=updated_at,
                    )
                    for _, path, size_chars, created_at, updated_at in page_result.all()
                )

                entries.sort(key=lambda entry: (entry.kind != "directory", entry.path))
                return entries[:limit]
        except SQLAlchemyError as e:
            logger.error(f"Failed to list wiki tree entries for {owner_user_id}: {e}")
            raise

    async def search_wiki_page_candidates(
        self,
        owner_user_id: str,
        query: str,
        *,
        prefix: str | None = None,
        limit: int,
    ) -> list[WikiPageData]:
        """Return wiki pages whose path or content contains ``query`` case-insensitively."""
        limit = _validate_positive_query_limit("search_wiki_page_candidates", limit)
        if not isinstance(query, str) or not query:
            raise ValueError("search_wiki_page_candidates: query must be a non-empty string")
        if query != query.strip():
            raise ValueError("search_wiki_page_candidates: query cannot include leading or trailing whitespace")
        try:
            pattern = f"%{_escape_like_pattern(query)}%"
            async with self.async_session_factory() as session:
                stmt = (
                    select(WikiPage)
                    .where(WikiPage.owner_user_id == owner_user_id)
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
                result = await session.execute(stmt)
                return [self._wiki_page_to_data(row) for row in result.scalars().all()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to search wiki page candidates for {owner_user_id}: {e}")
            raise

    async def upsert_wiki_page(
        self,
        owner_user_id: str,
        path: str,
        content: str,
        *,
        expected_updated_at: datetime | None = None,
        check_cas: bool = False,
    ) -> WikiPageData | None:
        """Create or update a wiki page, optionally guarded by ``updated_at`` CAS."""
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(WikiPage)
                    .where(WikiPage.owner_user_id == owner_user_id, WikiPage.path == path)
                    .with_for_update()
                )
                result = await session.execute(stmt)
                row = result.scalar_one_or_none()

                if check_cas:
                    expected_present = expected_updated_at is not None
                    if (row is not None) != expected_present:
                        return None
                    if row is not None and row.updated_at != expected_updated_at:
                        return None

                now = utc_now_naive()
                if row:
                    row.content = content
                    row.updated_at = now
                else:
                    row = WikiPage(
                        owner_user_id=owner_user_id,
                        path=path,
                        content=content,
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(row)

                await session.commit()
                return self._wiki_page_to_data(row)
        except IntegrityError:
            if check_cas and expected_updated_at is None:
                return None
            raise
        except SQLAlchemyError as e:
            logger.error(f"Failed to upsert wiki page {path} for {owner_user_id}: {e}")
            raise

    async def delete_wiki_page(
        self,
        owner_user_id: str,
        path: str,
        *,
        expected_updated_at: datetime,
    ) -> bool | None:
        """Delete a wiki page guarded by ``updated_at`` CAS."""
        try:
            async with self.async_session_factory() as session:
                stmt = (
                    select(WikiPage)
                    .where(WikiPage.owner_user_id == owner_user_id, WikiPage.path == path)
                    .with_for_update()
                )
                result = await session.execute(stmt)
                row = result.scalar_one_or_none()
                if row is None:
                    return False
                if row.updated_at != expected_updated_at:
                    return None

                await session.delete(row)
                await session.commit()
                return True
        except SQLAlchemyError as e:
            logger.error(f"Failed to delete wiki page {path} for {owner_user_id}: {e}")
            raise

    def _wiki_page_to_data(self, row: WikiPage) -> WikiPageData:
        return WikiPageData(
            owner_user_id=row.owner_user_id,
            path=row.path,
            content=row.content,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )
