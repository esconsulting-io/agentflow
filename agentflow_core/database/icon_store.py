"""Tenant icon library rows, read and written for the icon endpoints.

Each function runs inside the caller's session, so the endpoint keeps its transaction and audits its writes in it.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database.migration_models import IconAsset


async def list_icons(session: AsyncSession) -> list[tuple[UUID, str]]:
    """Every icon's ``(id, name)``, ordered by name then id."""
    rows = (await session.execute(select(IconAsset.id, IconAsset.name).order_by(IconAsset.name, IconAsset.id))).all()
    return [(row.id, row.name) for row in rows]


async def lock_and_count_icons(session: AsyncSession) -> int | None:
    """Take the tenant upload lock for the rest of the transaction, then count the stored icons."""
    # Uploads serialize only the capacity check and insert; no image work is performed under this lock.
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtext('tenant_icon_upload'))"))
    return await session.scalar(select(func.count()).select_from(IconAsset))


async def insert_icon(session: AsyncSession, asset_id: UUID, name: str, png: bytes) -> None:
    """Add one icon and flush it, so constraint failures surface here."""
    session.add(IconAsset(id=asset_id, name=name, png=png))
    await session.flush()


async def read_icon_png(session: AsyncSession, asset_id: UUID) -> bytes | None:
    """An icon's PNG pixels, or None when no such icon exists."""
    return await session.scalar(select(IconAsset.png).where(IconAsset.id == asset_id))


async def rename_icon(session: AsyncSession, asset_id: UUID, name: str) -> tuple[bool, str | None]:
    """Lock the icon row and rename it: ``(found, previous name)``."""
    previous = await session.scalar(select(IconAsset.name).where(IconAsset.id == asset_id).with_for_update())
    row = (
        await session.execute(
            update(IconAsset).where(IconAsset.id == asset_id).values(name=name).returning(IconAsset.id)
        )
    ).scalar_one_or_none()
    return row is not None, previous


async def delete_icon(session: AsyncSession, asset_id: UUID) -> str | None:
    """Delete one icon and return its name, or None when no such icon exists."""
    return await session.scalar(delete(IconAsset).where(IconAsset.id == asset_id).returning(IconAsset.name))
