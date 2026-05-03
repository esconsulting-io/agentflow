"""Agent-scoped knowledge-base request validation."""

import asyncio
from typing import Any

from fastapi import HTTPException

from app.endpoints.knowledge_bases.helpers import get_authorized_kb_from_database
from app.endpoints.shared import logger
from app.middleware.auth0_middleware import Auth0User


async def resolve_agent_knowledge_base_scope(
    *,
    db: Any,
    agent_db_id: str | None,
    agent_label: str,
    requested_kb_ids: list[str] | None,
    current_user: Auth0User,
) -> list[str] | None:
    """Return requested KB IDs after verifying assignment and caller read access."""
    if not requested_kb_ids:
        return None

    if not agent_db_id:
        logger.warning(f"Run-scoped KB search denied because agent '{agent_label}' has no database id")
        raise HTTPException(
            status_code=403,
            detail="No requested knowledge bases are assigned to this agent.",
        )

    assigned_kb_ids = set(await db.get_knowledge_bases(agent_db_id))
    denied_kb_ids = [kb_id for kb_id in requested_kb_ids if kb_id not in assigned_kb_ids]
    if denied_kb_ids:
        logger.warning(f"Run-scoped KB search denied {len(denied_kb_ids)} KB(s) not assigned to agent '{agent_label}'")
        denied_ids = ", ".join(denied_kb_ids)
        if len(denied_kb_ids) == len(requested_kb_ids):
            detail = "No requested knowledge bases are assigned to this agent."
        else:
            detail = "One or more requested knowledge bases are not assigned to this agent."
        raise HTTPException(status_code=403, detail=f"{detail} Denied knowledge base IDs: {denied_ids}")

    await asyncio.gather(*(get_authorized_kb_from_database(kb_id, current_user) for kb_id in requested_kb_ids))

    return list(requested_kb_ids)
