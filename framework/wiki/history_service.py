"""Personal wiki page history and trash, restored by the user.

Every delete, replace and edit of a personal wiki page records the page's prior content in ``wiki_page_versions`` in
the same transaction (see ``_WikiMixin``). This module lists those versions for the owning user in one scope
partition and restores them. There is deliberately no agent tool over it: restore is a user action in the SPA.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
from typing import Literal
import uuid

from framework.database._wiki_mixin import WIKI_PAGE_VERSION_RETENTION_DAYS
from framework.database.base import WikiPageData, WikiPageVersionData, WikiPageVersionSummaryData
from framework.database.connection import get_database
from framework.wiki.wiki_service import (
    MAX_WIKI_CURSOR_CHARS,
    WikiPageExists,
    WikiPageNotFound,
    WikiScopePartition,
    _conflict_error,
    _invalidate_prompt_cache,
    _resolved_partition_key,
    _scope_partition_kwargs,
    _validate_pagination,
    validate_wiki_page_path,
)

__all__ = [
    "WIKI_PAGE_VERSION_RETENTION_DAYS",
    "WikiPageVersionNotFound",
    "WikiPageVersionPage",
    "get_wiki_page_version",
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
        _validate_pagination(self.next_cursor, self.has_more)


def _validate_version_id(version_id: str) -> str:
    try:
        parsed = uuid.UUID(version_id)
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError("version_id must be a UUID") from exc
    if str(parsed) != version_id:
        raise ValueError("version_id must be a canonical lowercase UUID")
    return version_id


def _cursor_scope(
    user_id: str, scope_partition_key: str | None, listing: Literal["trash", "history"], path: str | None
):
    payload = json.dumps([user_id, scope_partition_key, listing, path], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def _encode_cursor(entry: WikiPageVersionSummaryData, *, scope: str) -> str:
    payload = json.dumps(
        {"id": entry.id, "recorded_at": entry.recorded_at.isoformat(), "scope": scope, "version": 1},
        separators=(",", ":"),
        sort_keys=True,
    )
    return base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")


def _decode_cursor(cursor: str, *, scope: str) -> tuple[datetime, str]:
    if not isinstance(cursor, str) or not cursor or len(cursor) > MAX_WIKI_CURSOR_CHARS:
        raise ValueError("cursor is invalid")
    try:
        padding = "=" * (-len(cursor) % 4)
        payload = json.loads(base64.b64decode(f"{cursor}{padding}", altchars=b"-_", validate=True).decode())
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("cursor is invalid") from exc
    if not isinstance(payload, dict) or set(payload) != {"id", "recorded_at", "scope", "version"}:
        raise ValueError("cursor is invalid")
    if payload["version"] != 1 or payload["scope"] != scope or not isinstance(payload["recorded_at"], str):
        raise ValueError("cursor is invalid")
    version_id = _validate_version_id(payload["id"])
    try:
        recorded_at = datetime.fromisoformat(payload["recorded_at"])
    except ValueError as exc:
        raise ValueError("cursor is invalid") from exc
    return recorded_at, version_id


async def _list_versions(
    user_id: str,
    *,
    listing: Literal["trash", "history"],
    path: str | None,
    cursor: str | None,
    limit: int,
    partition: WikiScopePartition | None,
) -> WikiPageVersionPage:
    if type(limit) is not int or limit < 1:
        raise ValueError("limit must be a positive integer")
    scope_partition_key = _resolved_partition_key(partition)
    scope = _cursor_scope(user_id, scope_partition_key, listing, path)
    before = _decode_cursor(cursor, scope=scope) if cursor is not None else None
    db = await get_database()
    rows = await db.list_wiki_page_versions(
        user_id,
        **_scope_partition_kwargs(scope_partition_key),
        path=path,
        deleted_only=listing == "trash",
        before=before,
        limit=limit + 1,
    )
    entries = rows[:limit]
    has_more = len(rows) > limit
    next_cursor = _encode_cursor(entries[-1], scope=scope) if has_more else None
    return WikiPageVersionPage(entries=entries, next_cursor=next_cursor, has_more=has_more)


async def list_wiki_trash_page(
    user_id: str,
    *,
    cursor: str | None = None,
    limit: int,
    partition: WikiScopePartition | None = None,
) -> WikiPageVersionPage:
    """List the user's deleted pages in this partition, newest first."""
    return await _list_versions(user_id, listing="trash", path=None, cursor=cursor, limit=limit, partition=partition)


async def list_wiki_page_history_page(
    user_id: str,
    path: str,
    *,
    cursor: str | None = None,
    limit: int,
    partition: WikiScopePartition | None = None,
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
    partition: WikiScopePartition | None = None,
) -> WikiPageVersionData:
    validated_id = _validate_version_id(version_id)
    db = await get_database()
    version = await db.get_wiki_page_version(
        user_id, validated_id, **_scope_partition_kwargs(_resolved_partition_key(partition))
    )
    if version is None:
        raise WikiPageVersionNotFound(validated_id)
    return version


async def restore_wiki_page_version(
    user_id: str,
    version_id: str,
    *,
    expected_updated_at: datetime | None,
    partition: WikiScopePartition | None = None,
) -> WikiPageData:
    """Restore a version to its path; never silently overwrites a live page.

    Omit ``expected_updated_at`` to restore into an empty path (``WikiPageExists`` when it is occupied). Pass the live
    page's ``updated_at`` to restore over it; the live content is recorded as a ``replaced`` version first.
    """
    version = await get_wiki_page_version(user_id, version_id, partition=partition)
    db = await get_database()
    scope_partition_kwargs = _scope_partition_kwargs(_resolved_partition_key(partition))
    status, page = await db.restore_wiki_page_version(
        user_id,
        version.id,
        **scope_partition_kwargs,
        expected_updated_at=expected_updated_at,
    )
    if status == "version_not_found":
        raise WikiPageVersionNotFound(version.id)
    if status == "exists":
        raise WikiPageExists(version.path)
    if status == "not_found":
        raise WikiPageNotFound(version.path)
    if status == "conflict":
        raise await _conflict_error(user_id, version.path, scope_partition_kwargs)
    if status != "restored" or page is None:
        raise RuntimeError(f"unknown wiki restore status: {status!r}")
    _invalidate_prompt_cache(user_id)
    return page
