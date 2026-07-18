"""Helpers for validating and reconciling agent knowledge-base grants."""

from __future__ import annotations

from typing import Any
import uuid

import sqlalchemy as sa

from framework.database.migration_models import AgentKnowledgeBases, KnowledgeBaseModel


async def validate_knowledge_base_ids(
    db: Any,
    knowledge_bases: list[str] | None,
    *,
    agent_id: str | None = None,
    session: Any | None = None,
    lock_for_assignment: bool = False,
) -> list[str]:
    """Validate available KBs while retaining existing disabled registrations."""
    if knowledge_bases is None:
        return []
    if not isinstance(knowledge_bases, list):
        raise ValueError("Knowledge base ids must be a list")
    if not knowledge_bases:
        return []

    validated: list[str] = []
    seen: set[str] = set()
    uuid_ids: list[uuid.UUID] = []
    for raw_id in knowledge_bases:
        if not isinstance(raw_id, str):
            raise ValueError("Knowledge base ids must be strings")
        try:
            parsed = uuid.UUID(raw_id)
        except ValueError as exc:
            raise ValueError(f"Invalid knowledge base id: {raw_id}") from exc

        kb_id = str(parsed)
        if raw_id != kb_id:
            raise ValueError(f"Knowledge base id must use canonical UUID form: {raw_id}")
        if kb_id in seen:
            raise ValueError(f"Duplicate knowledge base id: {kb_id}")
        seen.add(kb_id)
        validated.append(kb_id)
        uuid_ids.append(parsed)

    async def load_existing(active_session: Any) -> set[str]:
        availability = KnowledgeBaseModel.available.is_(True)
        if agent_id is not None:
            availability = sa.or_(
                availability,
                sa.exists(
                    sa.select(1).where(
                        AgentKnowledgeBases.agent_id == agent_id,
                        AgentKnowledgeBases.knowledge_base_id == KnowledgeBaseModel.id,
                        AgentKnowledgeBases.is_active.is_(True),
                    )
                ),
            )
        query = sa.select(KnowledgeBaseModel.id).where(
            KnowledgeBaseModel.id.in_(uuid_ids),
            KnowledgeBaseModel.is_active.is_(True),
            availability,
        )
        if lock_for_assignment:
            query = query.with_for_update(read=True)
        rows = await active_session.execute(query)
        return {str(kb_id) for kb_id in rows.scalars().all()}

    if session is None:
        async with db.async_session_factory() as owned_session:
            existing = await load_existing(owned_session)
    else:
        existing = await load_existing(session)

    missing = [kb_id for kb_id in validated if kb_id not in existing]
    if missing:
        raise ValueError(f"Knowledge base ids not found, inactive, or unavailable: {', '.join(missing)}")

    return validated
