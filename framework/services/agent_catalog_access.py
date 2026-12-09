"""Read authority for the scoped catalog definitions an agent references."""

from collections.abc import Sequence

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from framework.identity.principal import AuthenticatedPrincipal
from framework.services.catalog_scope_policy import can_read_catalog_owner


class AgentCatalogAccessDenied(PermissionError):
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
