"""Read authority for the scoped catalog definitions an agent references."""

from collections.abc import Sequence
from typing import cast

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.catalog_scope_policy import can_read_catalog_owner
from agentflow_core.database.catalog_assignment_reads import active_agent_creators
from agentflow_core.database.errors import AgentsNotFoundError
from agentflow_core.identity.authorization import (
    AGENT_CONFIGURATION_DENIED_MESSAGE,
    principal_can_administer_agent_resources,
    principal_can_change_owned_resource,
    principal_can_see_tool,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.knowledge.access_policy import KnowledgeBaseReadSubject, can_read_knowledge_base


class AgentCatalogAccessDenied(PermissionError):
    pass


class AgentResourceNotVisible(LookupError):
    def __init__(self, *, tool_ids: list[str], knowledge_base_ids: list[str]) -> None:
        self.tool_ids = tool_ids
        self.knowledge_base_ids = knowledge_base_ids
        super().__init__(f"Resources not found: {', '.join([*tool_ids, *knowledge_base_ids])}")


class AgentNotConfigurable(PermissionError):
    pass


async def require_agent_catalog_read_access(
    session: AsyncSession,
    principal: AuthenticatedPrincipal,
    *,
    skill_ids: Sequence[str],
    artifact_type_ids: Sequence[str],
    prompt_block_ids: Sequence[str] = (),
    agent_id: str | None = None,
) -> None:
    """Read all selected owners together; creation callers already hold the resource SHARE locks."""
    if not (skill_ids or artifact_type_ids or prompt_block_ids):
        return
    owners = (
        (
            await session.execute(
                text("""
        SELECT owner_scope FROM skills WHERE id=ANY(CAST(:skills AS uuid[]))
        UNION ALL SELECT owner_scope FROM artifacts WHERE id=ANY(CAST(:artifacts AS uuid[]))
        UNION ALL SELECT owner_scope FROM prompt_blocks
            WHERE name=ANY(CAST(:blocks AS text[])) AND archived_at IS NULL
              AND (owner_agent_id IS NULL OR owner_agent_id=:agent_id)
    """),
                {
                    "skills": list(skill_ids),
                    "artifacts": list(artifact_type_ids),
                    "blocks": list(prompt_block_ids),
                    "agent_id": agent_id,
                },
            )
        )
        .scalars()
        .all()
    )
    if any(not can_read_catalog_owner(owner, principal) for owner in owners):
        raise AgentCatalogAccessDenied("An agent resource is outside the selected catalog scope.")


async def require_agent_resource_visibility(
    session: AsyncSession,
    principal: AuthenticatedPrincipal,
    *,
    tool_ids: Sequence[str],
    knowledge_base_ids: Sequence[str],
) -> None:
    """A non-admin references only the tools (``principal_can_see_tool``) and knowledge bases
    (``can_read_knowledge_base``) they can see; a hidden id is reported as not found, like an unknown one. Call it in
    the transaction that writes the assignments: it share-locks the tool rows."""
    if principal_can_administer_agent_resources(principal) or not (tool_ids or knowledge_base_ids):
        return
    # FOR SHARE: a concurrent un-share (which updates the row) waits for this transaction's assignments, or this
    # read waits for it and sees the tool private.
    tools = (
        await session.execute(
            text("""
        SELECT id::text AS id, available, is_public, created_by_user_id FROM tools
            WHERE id = ANY(CAST(:ids AS uuid[])) FOR SHARE
    """),
            {"ids": list(tool_ids)},
        )
    ).all()
    knowledge_bases = (
        await session.execute(
            text("""
        SELECT id::text AS id, is_public, created_by_user_id FROM knowledge_bases WHERE id = ANY(CAST(:ids AS uuid[]))
    """),
            {"ids": list(knowledge_base_ids)},
        )
    ).all()
    hidden_tools = sorted(
        row.id
        for row in tools
        if not principal_can_see_tool(
            principal, available=row.available, is_public=row.is_public, created_by_user_id=row.created_by_user_id
        )
    )
    hidden_kbs = sorted(
        row.id
        for row in knowledge_bases
        if not can_read_knowledge_base(cast(KnowledgeBaseReadSubject, row), user_id=principal.user_id)
    )
    if hidden_tools or hidden_kbs:
        raise AgentResourceNotVisible(tool_ids=hidden_tools, knowledge_base_ids=hidden_kbs)


async def require_configurable_agents(
    session: AsyncSession, principal: AuthenticatedPrincipal, agent_ids: Sequence[str]
) -> None:
    """Every agent in ``agent_ids`` exists (else ``AgentsNotFoundError``) and ``principal`` may change it (else
    ``AgentNotConfigurable``), in one read."""
    if not agent_ids:
        return
    creators = await active_agent_creators(session, list(agent_ids))
    if missing := tuple(agent_id for agent_id in agent_ids if agent_id not in creators):
        raise AgentsNotFoundError(missing)
    if not all(principal_can_change_owned_resource(principal, creator) for creator in creators.values()):
        raise AgentNotConfigurable(AGENT_CONFIGURATION_DENIED_MESSAGE)
