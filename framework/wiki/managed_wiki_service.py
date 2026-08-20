"""Scoped managed wiki reads and owner-only administration."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
import uuid

import sqlalchemy as sa
from sqlalchemy import and_, or_, select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert

from framework.database.connection import get_database
from framework.database.migration_models import ManagedWikiPage
from framework.execution.scoped_runtime import runtime_resource_decisions
from framework.plugins.contracts import ScopeRef
from framework.wiki.wiki_service import validate_wiki_page_content, validate_wiki_page_path


@dataclass(frozen=True, slots=True)
class ManagedWikiPageData:
    id: str
    provider: str
    owner_scope_type: str
    owner_scope_id: str
    path: str
    content: str
    status: Literal["draft", "published"]
    created_by_user_id: str
    created_at: datetime
    updated_at: datetime


def _to_data(row: ManagedWikiPage) -> ManagedWikiPageData:
    return ManagedWikiPageData(
        id=str(row.id),
        provider=row.provider,
        owner_scope_type=row.owner_scope_type,
        owner_scope_id=row.owner_scope_id,
        path=row.path,
        content=row.content,
        status=row.status,
        created_by_user_id=row.created_by_user_id,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _canonical_runtime_owners(principal: Any) -> set[tuple[str, str, str]]:
    provider = getattr(principal, "runtime_provider", None)
    path = getattr(principal, "runtime_scope_path", ())
    if not isinstance(provider, str) or not provider or not isinstance(path, (list, tuple)):
        return set()
    owners: set[tuple[str, str, str]] = set()
    for segment in path:
        if not isinstance(segment, dict):
            continue
        scope_type = segment.get("scopeType") or segment.get("scope_type")
        scope_id = segment.get("scopeId") or segment.get("scope_id")
        segment_provider = segment.get("provider") or provider
        if all(isinstance(value, str) and value for value in (segment_provider, scope_type, scope_id)):
            owners.add((segment_provider, scope_type, scope_id))
    return owners


def managed_wiki_page_is_readable(page: ManagedWikiPageData, principal: Any) -> bool:
    """Require path ancestry plus an explicit positive signed page decision."""
    owner = (page.provider, page.owner_scope_type, page.owner_scope_id)
    if page.status != "published" or owner not in _canonical_runtime_owners(principal):
        return False
    decision = runtime_resource_decisions(principal).get(("wiki", page.id))
    return decision is not None and decision.enabled is True


async def list_managed_wiki_pages(principal: Any) -> list[ManagedWikiPageData]:
    owners = _canonical_runtime_owners(principal)
    if not owners:
        return []
    db = await get_database()
    async with db.async_session_factory() as session:
        rows = (
            await session.execute(
                select(ManagedWikiPage)
                .where(
                    ManagedWikiPage.status == "published",
                    tuple_(
                        ManagedWikiPage.provider,
                        ManagedWikiPage.owner_scope_type,
                        ManagedWikiPage.owner_scope_id,
                    ).in_(sorted(owners)),
                )
                .order_by(ManagedWikiPage.path, ManagedWikiPage.id)
            )
        ).scalars()
        pages = [_to_data(row) for row in rows]
    return [page for page in pages if managed_wiki_page_is_readable(page, principal)]


async def get_managed_wiki_page(page_id: str, principal: Any) -> ManagedWikiPageData | None:
    page_uuid = uuid.UUID(page_id)
    db = await get_database()
    async with db.async_session_factory() as session:
        row = (
            await session.execute(select(ManagedWikiPage).where(ManagedWikiPage.id == page_uuid))
        ).scalar_one_or_none()
    page = _to_data(row) if row is not None else None
    return page if page is not None and managed_wiki_page_is_readable(page, principal) else None


def _admin_owner_refs(path: Sequence[ScopeRef]) -> tuple[tuple[str, str, str], ...]:
    owners = tuple((ref.provider, ref.scope_type, ref.scope_id) for ref in path)
    if not owners or len(set(owners)) != len(owners):
        raise ValueError("managed wiki admin path must contain unique canonical scopes")
    return owners


async def list_managed_wiki_pages_for_admin(path: Sequence[ScopeRef]) -> list[ManagedWikiPageData]:
    """List leaf-owned drafts plus published pages inherited through ``path``."""
    owners = _admin_owner_refs(path)
    leaf = owners[-1]
    db = await get_database()
    async with db.async_session_factory() as session:
        rows = (
            await session.execute(
                select(ManagedWikiPage)
                .where(
                    tuple_(
                        ManagedWikiPage.provider,
                        ManagedWikiPage.owner_scope_type,
                        ManagedWikiPage.owner_scope_id,
                    ).in_(owners),
                    or_(
                        ManagedWikiPage.status == "published",
                        and_(
                            ManagedWikiPage.provider == leaf[0],
                            ManagedWikiPage.owner_scope_type == leaf[1],
                            ManagedWikiPage.owner_scope_id == leaf[2],
                        ),
                    ),
                )
                .order_by(ManagedWikiPage.path, ManagedWikiPage.id)
            )
        ).scalars()
        return [_to_data(row) for row in rows]


async def get_managed_wiki_page_for_admin(
    page_id: str,
    path: Sequence[ScopeRef],
) -> ManagedWikiPageData | None:
    """Read a page through the same ancestry and draft rules as the admin list."""
    page_uuid = uuid.UUID(page_id)
    owners = _admin_owner_refs(path)
    leaf = owners[-1]
    db = await get_database()
    async with db.async_session_factory() as session:
        row = (
            await session.execute(
                select(ManagedWikiPage).where(
                    ManagedWikiPage.id == page_uuid,
                    tuple_(
                        ManagedWikiPage.provider,
                        ManagedWikiPage.owner_scope_type,
                        ManagedWikiPage.owner_scope_id,
                    ).in_(owners),
                )
            )
        ).scalar_one_or_none()
    if row is None:
        return None
    page = _to_data(row)
    owner = (page.provider, page.owner_scope_type, page.owner_scope_id)
    return page if page.status == "published" or owner == leaf else None


async def upsert_managed_wiki_page(
    *,
    provider: str,
    owner_scope_type: str,
    owner_scope_id: str,
    path: str,
    content: str,
    status: Literal["draft", "published"],
    actor_user_id: str,
) -> ManagedWikiPageData:
    values = (provider, owner_scope_type, owner_scope_id, actor_user_id)
    if any(not isinstance(value, str) or not value or value != value.strip() for value in values):
        raise ValueError("managed wiki owner and actor fields must be canonical non-empty strings")
    validated_path = validate_wiki_page_path(path)
    validated_content = validate_wiki_page_content(content)
    if status not in {"draft", "published"}:
        raise ValueError("managed wiki status must be draft or published")
    insert_stmt = pg_insert(ManagedWikiPage).values(
        provider=provider,
        owner_scope_type=owner_scope_type,
        owner_scope_id=owner_scope_id,
        path=validated_path,
        content=validated_content,
        status=status,
        created_by_user_id=actor_user_id,
    )
    statement = insert_stmt.on_conflict_do_update(
        index_elements=["provider", "owner_scope_type", "owner_scope_id", "path"],
        set_={
            "content": insert_stmt.excluded.content,
            "status": insert_stmt.excluded.status,
            "created_by_user_id": insert_stmt.excluded.created_by_user_id,
            "updated_at": sa.func.now(),
        },
    ).returning(ManagedWikiPage)
    db = await get_database()
    async with db.async_session_factory() as session:
        row = (await session.execute(statement)).scalar_one()
        await session.commit()
        return _to_data(row)
