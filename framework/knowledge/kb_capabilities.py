"""Convergence for the tool bundle implied by an active KB assignment."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

from sqlalchemy import text

from framework.tools.assignment import SYSTEM_DEFAULT_ASSIGNMENT_SOURCE

KB_CAPABILITY_TOOL_NAMES = ("retrieval", "list_knowledge_bases", "read_kb_document")
KB_CAPABILITY_CONFIG_KEY = "_managed_by_kb_capability"


async def sync_knowledge_base_capability_assignments(
    db: Any,
    *,
    agent_ids: Collection[str] | None = None,
    session: Any | None = None,
) -> int:
    """Converge the tool bundle implied by active KB assignments.

    Rows created by this rule carry a private config marker so they can be
    removed when the last KB is unassigned without touching decorator defaults.
    Existing active system-default rows without that marker are left exactly
    as-is, while an inactive system-default row is reactivated so a stale
    catalog disable cannot hide a KB capability. User-owned rows, including
    durable explicit disables, are never changed.
    """
    requested_ids = list(agent_ids) if agent_ids is not None else None

    async def _upsert(scoped_session: Any) -> int:
        await scoped_session.execute(
            text("""
                DELETE FROM agent_tools
                WHERE assignment_source = :assignment_source
                  AND COALESCE(config, '{}'::jsonb)->>'_managed_by_kb_capability' = 'true'
                  AND tool_id IN (SELECT id FROM tools WHERE name = ANY(:tool_names))
                  AND agent_id IN (
                      SELECT a.id
                      FROM agents a
                      WHERE a.is_active = true
                        AND (
                            CAST(:agent_ids AS text[]) IS NULL
                            OR a.id::text = ANY(CAST(:agent_ids AS text[]))
                        )
                        AND NOT EXISTS (
                            SELECT 1
                            FROM agent_knowledge_bases akb
                            WHERE akb.agent_id = a.id AND akb.is_active = true
                        )
                  )
            """),
            {
                "tool_names": list(KB_CAPABILITY_TOOL_NAMES),
                "agent_ids": requested_ids,
                "assignment_source": SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
            },
        )
        result = await scoped_session.execute(
            text("""
                INSERT INTO agent_tools (agent_id, tool_id, config, is_active, assignment_source)
                SELECT DISTINCT
                    a.id,
                    t.id,
                    jsonb_build_object('_managed_by_kb_capability', true),
                    true,
                    :assignment_source
                FROM agents a
                JOIN agent_knowledge_bases akb
                  ON akb.agent_id = a.id AND akb.is_active = true
                JOIN tools t
                  ON t.name = ANY(:tool_names) AND t.is_active = true
                WHERE a.is_active = true
                  AND (
                      CAST(:agent_ids AS text[]) IS NULL
                      OR a.id::text = ANY(CAST(:agent_ids AS text[]))
                  )
                ON CONFLICT (agent_id, tool_id) DO UPDATE SET
                    is_active = true,
                    updated_at = CURRENT_TIMESTAMP
                WHERE agent_tools.assignment_source = :assignment_source
                  AND (
                      COALESCE(agent_tools.config, '{}'::jsonb)->>'_managed_by_kb_capability' = 'true'
                      OR agent_tools.is_active IS NOT TRUE
                  )
            """),
            {
                "tool_names": list(KB_CAPABILITY_TOOL_NAMES),
                "agent_ids": requested_ids,
                "assignment_source": SYSTEM_DEFAULT_ASSIGNMENT_SOURCE,
            },
        )
        return result.rowcount or 0

    if session is not None:
        return await _upsert(session)

    async with db.async_session_factory() as owned_session:
        upserted = await _upsert(owned_session)
        await owned_session.commit()
    return upserted
