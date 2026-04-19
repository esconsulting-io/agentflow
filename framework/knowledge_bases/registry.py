"""
Knowledge base registry — agent-scoped DB reads.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import text as sa_text


@dataclass(slots=True, frozen=True)
class KnowledgeBase:
    """Knowledge base catalog entry visible to an agent."""

    id: str
    name: str
    description: str | None


async def list_knowledge_bases(
    *,
    db,
    agent_id: str | None = None,
    scope: list[str] | None = None,
) -> list[KnowledgeBase]:
    """KBs visible to an agent, sorted by name.

    - ``agent_id=None`` returns every active KB in the tenant.
    - ``scope`` is an allowlist intersect (KB ids) for per-call narrowing;
      it can't grant KBs the agent isn't already entitled to via the
      ``agent_knowledge_bases`` junction.
    """
    async with db.async_session_factory() as session:
        if agent_id:
            result = await session.execute(
                sa_text(
                    "SELECT kb.id::text, kb.name, kb.description "
                    "FROM knowledge_bases kb "
                    "JOIN agent_knowledge_bases ak ON kb.id = ak.knowledge_base_id "
                    "WHERE ak.agent_id = :agent_id AND ak.is_active = true AND kb.is_active = true "
                    "ORDER BY kb.name"
                ),
                {"agent_id": agent_id},
            )
        else:
            result = await session.execute(
                sa_text("SELECT id::text, name, description FROM knowledge_bases WHERE is_active = true ORDER BY name")
            )
        rows = result.all()

    catalog = [KnowledgeBase(id=str(r.id), name=r.name, description=r.description) for r in rows]
    if scope is not None:
        allowed = set(scope)
        catalog = [kb for kb in catalog if kb.id in allowed]
    return catalog


async def get_knowledge_base(db, id_or_name: str) -> KnowledgeBase | None:
    """Look up a knowledge base by id (UUID) or name."""
    async with db.async_session_factory() as session:
        row = await session.execute(
            sa_text(
                "SELECT id::text, name, description FROM knowledge_bases "
                "WHERE (name = :v OR id::text = :v) AND is_active = true LIMIT 1"
            ),
            {"v": id_or_name},
        )
        result = row.first()
    return KnowledgeBase(id=str(result.id), name=result.name, description=result.description) if result else None
