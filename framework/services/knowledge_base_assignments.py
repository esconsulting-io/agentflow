"""Helpers for validating and reconciling agent knowledge-base grants."""

from __future__ import annotations

from typing import Any
import uuid

import sqlalchemy as sa

from framework.database.migration_models import KnowledgeBaseModel


async def validate_knowledge_base_ids(db: Any, knowledge_bases: list[str] | None) -> list[str]:
    """Normalize, dedupe, and verify active KB UUIDs before assignment."""
    if not knowledge_bases:
        return []

    normalized: list[str] = []
    seen: set[str] = set()
    uuid_ids: list[uuid.UUID] = []
    for raw_id in knowledge_bases:
        try:
            parsed = uuid.UUID(str(raw_id))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid knowledge base id: {raw_id}") from exc

        kb_id = str(parsed)
        if kb_id in seen:
            continue
        seen.add(kb_id)
        normalized.append(kb_id)
        uuid_ids.append(parsed)

    async with db.async_session_factory() as session:
        rows = await session.execute(
            sa.select(KnowledgeBaseModel.id).where(
                KnowledgeBaseModel.id.in_(uuid_ids),
                KnowledgeBaseModel.is_active.is_(True),
            )
        )
        existing = {str(kb_id) for kb_id in rows.scalars().all()}

    missing = [kb_id for kb_id in normalized if kb_id not in existing]
    if missing:
        raise ValueError(f"Knowledge base ids not found or inactive: {', '.join(missing)}")

    return normalized


async def reconcile_agent_knowledge_bases(db: Any, agent_id: str, knowledge_bases: list[str]) -> None:
    """Apply the minimal junction-table changes needed to match ``knowledge_bases``."""
    desired = set(knowledge_bases)
    current = set(await db.get_knowledge_bases(agent_id))

    for kb_id in current - desired:
        await db.unassign_knowledge_base(agent_id, kb_id)
    for kb_id in desired - current:
        await db.assign_knowledge_base(agent_id, kb_id)
