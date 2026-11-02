"""
Knowledge base registry — agent-scoped DB reads.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

from framework.knowledge.access_policy import read_policy_sql_predicate
from framework.knowledge.scope_policy import owner_scope_from_columns
from framework.plugins.contracts import ScopeRef
from framework.utils.db_session import session_scope


@dataclass(slots=True, frozen=True)
class KnowledgeBase:
    """Knowledge base catalog entry visible to an agent."""

    id: str
    name: str
    description: str | None
    available: bool = True
    owner_scope: ScopeRef | None = None


async def list_knowledge_bases(
    *,
    db,
    agent_id: str | None = None,
    scope: list[str] | None = None,
    user_id: str | None = None,
    include_private: bool = False,
    enforce_read_policy: bool = False,
    include_unavailable: bool = False,
    session: AsyncSession | None = None,
) -> list[KnowledgeBase]:
    """KBs visible to an agent, sorted by name.

    - ``agent_id=None`` returns every active KB in the tenant.
    - ``scope`` is an allowlist intersect (KB ids) for per-call narrowing;
      it can't grant KBs the agent isn't already entitled to via the
      ``agent_knowledge_bases`` junction.
    - ``enforce_read_policy`` applies owner/public/admin filtering for
      user-facing catalog paths. Internal agent catalogs leave it disabled so
      agents can see every assigned KB, including private assignments.
    """
    if enforce_read_policy and user_id is None:
        from framework.context.tool_context import get_is_tenant_admin, get_user_id

        user_id = get_user_id()
        include_private = include_private or get_is_tenant_admin()

    access_clause = ""
    access_params: dict[str, str] = {}
    if enforce_read_policy:
        access_clause, access_params = read_policy_sql_predicate(
            table_alias="kb",
            user_id=user_id,
            is_tenant_admin=include_private,
        )

    scope_clause = " AND kb.id::text = ANY(CAST(:scope_ids AS text[]))" if scope is not None else ""
    scope_params = {"scope_ids": scope} if scope is not None else {}
    availability_clause = "" if include_unavailable else " AND kb.available = true"

    async with session_scope(db, session) as scoped_session:
        if agent_id:
            result = await scoped_session.execute(
                sa_text(
                    "SELECT kb.id::text, kb.name, kb.description, kb.available, "
                    "kb.owner_provider, kb.owner_scope_type, kb.owner_scope_id "
                    "FROM knowledge_bases kb "
                    "JOIN agent_knowledge_bases ak ON kb.id = ak.knowledge_base_id "
                    "WHERE ak.agent_id = :agent_id AND ak.is_active = true "
                    f"AND kb.is_active = true{availability_clause} "
                    f"{access_clause}{scope_clause} "
                    "ORDER BY kb.name"
                ),
                {"agent_id": agent_id, **access_params, **scope_params},
            )
        else:
            result = await scoped_session.execute(
                sa_text(
                    "SELECT kb.id::text, kb.name, kb.description, kb.available, "
                    "kb.owner_provider, kb.owner_scope_type, kb.owner_scope_id "
                    "FROM knowledge_bases kb "
                    f"WHERE kb.is_active = true{availability_clause} {access_clause}{scope_clause} "
                    "ORDER BY kb.name"
                ),
                {**access_params, **scope_params},
            )
        rows = result.all()

    catalog = [
        KnowledgeBase(
            id=str(r.id),
            name=r.name,
            description=r.description,
            available=bool(r.available),
            owner_scope=owner_scope_from_columns(
                getattr(r, "owner_provider", None),
                getattr(r, "owner_scope_type", None),
                getattr(r, "owner_scope_id", None),
            ),
        )
        for r in rows
    ]
    return catalog


async def get_knowledge_base(db, id_or_name: str) -> KnowledgeBase | None:
    """Look up a knowledge base by id (UUID) or name."""
    async with db.async_session_factory() as session:
        row = await session.execute(
            sa_text(
                "SELECT id::text, name, description, available, "
                "owner_provider, owner_scope_type, owner_scope_id FROM knowledge_bases "
                "WHERE (name = :v OR id::text = :v) AND is_active = true AND available = true "
                "ORDER BY (id::text = :v) DESC, (owner_provider IS NULL) DESC LIMIT 2"
            ),
            {"v": id_or_name},
        )
        matches = row.all()
        exact_id_match = next((match for match in matches if str(match.id) == id_or_name), None)
        ownerless_name_match = next(
            (match for match in matches if match.name == id_or_name and match.owner_provider is None),
            None,
        )
        result = exact_id_match or ownerless_name_match
    return (
        KnowledgeBase(
            id=str(result.id),
            name=result.name,
            description=result.description,
            available=bool(result.available),
            owner_scope=owner_scope_from_columns(
                getattr(result, "owner_provider", None),
                getattr(result, "owner_scope_type", None),
                getattr(result, "owner_scope_id", None),
            ),
        )
        if result
        else None
    )


async def list_unbound_knowledge_base_ids(db) -> list[str]:
    """Return active legacy KBs that have never entered scoped governance."""
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa_text(
                "SELECT kb.id::text FROM knowledge_bases kb "
                "WHERE kb.is_active = true AND kb.available = true "
                "AND kb.owner_provider IS NULL "
                "AND NOT EXISTS ("
                "SELECT 1 FROM scoped_resource_bindings binding "
                "WHERE binding.resource_type = 'knowledge_base' "
                "AND binding.resource_id = kb.id::text"
                ") ORDER BY kb.id"
            )
        )
        return [str(row[0]) for row in result.all()]
