"""
Knowledge base registry — agent-scoped DB reads.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.agent_request_options import validate_exact_non_empty_string
from agentflow_core.context.tool_context import get_is_tenant_admin, get_user_id
from agentflow_core.database.proposed_assignments import assignment_text
from agentflow_core.knowledge.access_policy import read_policy_sql_predicate
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.plugins.knowledge_scope import owner_scope_from_columns
from agentflow_core.utils.db_session import session_scope


@dataclass(slots=True, frozen=True)
class KnowledgeBaseCatalogEntry:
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
) -> list[KnowledgeBaseCatalogEntry]:
    """KBs visible to an agent, sorted by name.

    - ``agent_id=None`` returns every active KB in the tenant.
    - ``scope`` is an allowlist intersect (KB ids) for per-call narrowing;
      it can't grant KBs the agent isn't already entitled to via the
      ``agent_knowledge_bases`` junction.
    - ``enforce_read_policy`` applies owner/public/admin filtering for
      user-facing catalog paths. Internal agent catalogs leave it disabled so
      agents can see every assigned KB, including private assignments.
    """
    validate_exact_non_empty_string(agent_id, "agent_id", required=False)
    if enforce_read_policy and user_id is None:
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
        assignment_join = ""
        assignment_clause = ""
        params = {**access_params, **scope_params}
        if agent_id is not None:
            assignment_join = " JOIN agent_knowledge_bases ak ON kb.id = ak.knowledge_base_id"
            assignment_clause = " AND ak.agent_id = :agent_id AND ak.archived_at IS NULL"
            params["agent_id"] = agent_id
        result = await scoped_session.execute(
            assignment_text(
                "SELECT kb.id::text, kb.name, kb.description, kb.available, "  # noqa: S608  # QRY-5[sql-builder]: literal join/filter clauses chosen here; values are bind params
                "kb.owner_provider, kb.owner_scope_type, kb.owner_scope_id "
                f"FROM knowledge_bases kb{assignment_join} WHERE kb.published_at IS NOT NULL AND kb.archived_at IS NULL"
                f"{availability_clause}{assignment_clause} {access_clause}{scope_clause} ORDER BY kb.name"
            ),
            params,
        )
        rows = result.all()

    catalog = [
        KnowledgeBaseCatalogEntry(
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


async def get_knowledge_base(
    db, id_or_name: str, *, session: AsyncSession | None = None
) -> KnowledgeBaseCatalogEntry | None:
    """Look up a knowledge base by id (UUID) or name."""
    async with session_scope(db, session) as scoped_session:
        row = await scoped_session.execute(
            sa_text(
                "SELECT id::text, name, description, available, "
                "owner_provider, owner_scope_type, owner_scope_id FROM knowledge_bases "
                "WHERE (name = :v OR id::text = :v) AND published_at IS NOT NULL AND archived_at IS NULL "
                "AND available = true "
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
        KnowledgeBaseCatalogEntry(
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
