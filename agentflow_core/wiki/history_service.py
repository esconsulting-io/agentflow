"""Personal wiki page history and trash, restored by the user.

Every delete, replace and edit of a personal wiki page records the page's prior content in ``wiki_page_versions`` in
the same transaction (see ``WikiStore``). This module lists those versions for the owning user in one scope
partition and restores them. There is deliberately no agent tool over it: restore is a user action in the SPA.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
import uuid

from agentflow_core.citations.wiki import parse_wiki_citation_locator
from agentflow_core.database.base import WikiPageData, WikiPageVersionData, WikiPageVersionSummaryData
from agentflow_core.database.connection import get_database
from agentflow_core.database.wiki_store import WIKI_PAGE_VERSION_RETENTION_DAYS, WikiStore
from agentflow_core.execution.runtime_partition import PersonalScopePartition
from agentflow_core.utils.datetime_utils import as_utc_aware
from agentflow_core.utils.text_digest import source_text_sha256
from agentflow_core.utils.wiki_paths import validate_wiki_page_path
from agentflow_core.wiki.cursors import decode_wiki_cursor, encode_wiki_cursor
from agentflow_core.wiki.wiki_service import (
    WikiPageExists,
    WikiPageNotFound,
    invalidate_wiki_prompt_cache,
    lost_write_race_error,
    validate_wiki_cursor,
    validate_wiki_pagination,
)
from agentflow_core.wiki_summaries import validate_wiki_list_limit

__all__ = [
    "WIKI_PAGE_VERSION_RETENTION_DAYS",
    "WikiPageVersionNotFound",
    "WikiPageVersionPage",
    "get_wiki_page_version",
    "read_wiki_citation",
    "list_wiki_page_history_page",
    "list_wiki_trash_page",
    "restore_wiki_page_version",
]


class WikiPageVersionNotFound(LookupError):
    """Raised when a version does not exist for this user and partition (or has expired)."""

    def __init__(self, version_id: str) -> None:
        super().__init__(f"wiki page version {version_id!r} not found")
        self.version_id = version_id


@dataclass(frozen=True, slots=True)
class WikiPageVersionPage:
    entries: list[WikiPageVersionSummaryData]
    next_cursor: str | None
    has_more: bool

    def __post_init__(self) -> None:
        validate_wiki_pagination(self.next_cursor, self.has_more)


def _validate_version_id(version_id: object) -> str:
    if not isinstance(version_id, str):
        raise ValueError("version_id must be a UUID")
    try:
        parsed = uuid.UUID(version_id)
    except ValueError as exc:
        raise ValueError("version_id must be a UUID") from exc
    if str(parsed) != version_id:
        raise ValueError("version_id must be a canonical lowercase UUID")
    return version_id


def _cursor_position(
    cursor: str,
    *,
    user_id: str,
    partition: PersonalScopePartition,
    listing: Literal["trash", "history"],
    path: str | None,
) -> tuple[datetime, str]:
    position = decode_wiki_cursor(
        validate_wiki_cursor(cursor), user_id=user_id, partition=partition, listing=listing, filters=(path,)
    )
    recorded_at = position.get("recorded_at")
    if set(position) != {"recorded_at", "id"} or not isinstance(recorded_at, str):
        raise ValueError("cursor is invalid")
    try:
        return as_utc_aware(datetime.fromisoformat(recorded_at)), _validate_version_id(position["id"])
    except ValueError as exc:
        raise ValueError("cursor is invalid") from exc


async def _list_versions(
    user_id: str,
    *,
    listing: Literal["trash", "history"],
    path: str | None,
    cursor: str | None,
    limit: int,
    partition: PersonalScopePartition,
) -> WikiPageVersionPage:
    validate_wiki_list_limit(limit)
    before = (
        _cursor_position(cursor, user_id=user_id, partition=partition, listing=listing, path=path)
        if cursor is not None
        else None
    )
    db = await get_database()
    rows = await WikiStore(db).list_wiki_page_versions(
        user_id,
        scope_partition_key=partition.scope_partition_key,
        path=path,
        deleted_only=listing == "trash",
        before=before,
        limit=limit + 1,
    )
    entries = rows[:limit]
    has_more = len(rows) > limit
    next_cursor = (
        encode_wiki_cursor(
            {"id": entries[-1].id, "recorded_at": entries[-1].recorded_at.isoformat()},
            user_id=user_id,
            partition=partition,
            listing=listing,
            filters=(path,),
        )
        if has_more
        else None
    )
    return WikiPageVersionPage(entries=entries, next_cursor=next_cursor, has_more=has_more)


async def list_wiki_trash_page(
    user_id: str,
    *,
    cursor: str | None = None,
    limit: int,
    partition: PersonalScopePartition,
) -> WikiPageVersionPage:
    """List the user's deleted pages in this partition, newest first."""
    return await _list_versions(user_id, listing="trash", path=None, cursor=cursor, limit=limit, partition=partition)


async def list_wiki_page_history_page(
    user_id: str,
    path: str,
    *,
    cursor: str | None = None,
    limit: int,
    partition: PersonalScopePartition,
) -> WikiPageVersionPage:
    """List every recorded version (deleted, replaced or edited) of one page path, newest first."""
    validated_path = validate_wiki_page_path(path)
    return await _list_versions(
        user_id, listing="history", path=validated_path, cursor=cursor, limit=limit, partition=partition
    )


async def get_wiki_page_version(
    user_id: str,
    version_id: str,
    *,
    partition: PersonalScopePartition,
) -> WikiPageVersionData:
    """Read one recorded version owned by the user in this partition."""
    validated_id = _validate_version_id(version_id)
    db = await get_database()
    version = await WikiStore(db).get_wiki_page_version(
        user_id, validated_id, scope_partition_key=partition.scope_partition_key
    )
    if version is None:
        raise WikiPageVersionNotFound(validated_id)
    return version


async def restore_wiki_page_version(
    user_id: str,
    version_id: str,
    *,
    expected_updated_at: datetime | None,
    partition: PersonalScopePartition,
) -> WikiPageData:
    """Restore a version to its path; never silently overwrites a live page.

    Omit ``expected_updated_at`` to restore into an empty path (``WikiPageExists`` when it is occupied). Pass the live
    page's ``updated_at`` to restore over it; the live content is recorded as a ``replaced`` version first.
    """
    version = await get_wiki_page_version(user_id, version_id, partition=partition)
    db = await get_database()
    status, page = await WikiStore(db).restore_wiki_page_version(
        user_id,
        version.id,
        scope_partition_key=partition.scope_partition_key,
        expected_updated_at=expected_updated_at,
    )
    if status == "version_not_found":
        raise WikiPageVersionNotFound(version.id)
    if status == "exists":
        raise WikiPageExists(version.path)
    if status == "not_found":
        raise WikiPageNotFound(version.path)
    if status == "conflict":
        raise await lost_write_race_error(user_id, version.path, partition)
    if status != "restored" or page is None:
        raise RuntimeError(f"unknown wiki restore status: {status!r}")
    invalidate_wiki_prompt_cache(user_id)
    return page


async def read_wiki_citation(user_id: str, source: str, *, partition: PersonalScopePartition) -> str | None:

    path, updated_at, digest = parse_wiki_citation_locator(source)
    db = await get_database()
    content = await WikiStore(db).get_wiki_citation_content(
        user_id, path, updated_at, scope_partition_key=partition.scope_partition_key
    )
    if content is None or source_text_sha256(content) != digest:
        return None
    return content
