"""Consistent read sessions and projected rows for the agent catalog."""

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.agent_registry_errors import DATABASE_UNAVAILABLE_ERRORS, AgentRegistryUnavailable
from agentflow_core.config.agent_identity import MAIN_AGENT_NAME
from agentflow_core.database.connection import get_database
from agentflow_core.settings.tenant_config_store import get_agent_display_name_overrides
from agentflow_core.utils.db_session import session_scope


@asynccontextmanager
async def agent_metadata_read_session(
    db: Any, *, agent_id: str, session: AsyncSession | None = None
) -> AsyncIterator[AsyncSession]:
    """Own a short, consistent metadata read without catalog-revision admission.

    A caller's ``session`` is yielded as is: its transaction, not a fresh REPEATABLE READ one, bounds the read.
    """
    try:
        async with session_scope(db, session) as read_session:
            if session is None:
                await read_session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            yield read_session
    except DATABASE_UNAVAILABLE_ERRORS as exc:
        raise AgentRegistryUnavailable(
            "Agent registry could not load the requested agent.",
            operation="get_agent_by_id",
            agent_id=agent_id,
        ) from exc


# Each assignment aggregate is a MATERIALIZED CTE so it runs once for the whole catalog. Inlined, the planner can
# rescan it once per agent when it underestimates live agents (archived_at has no statistics until agents is analyzed,
# and small tenant tables may never reach the autovacuum threshold). The CTEs sit in a subquery so the statement stays
# a plain SELECT.
_AGENT_CATALOG_SQL = """
                SELECT catalog.* FROM (
                WITH
                tool_agg AS MATERIALIZED (
                        SELECT at.agent_id, jsonb_agg(jsonb_build_object(
                                   'name', t.name, 'source', t.source,
                                   'assignment_valid', jsonb_typeof(at.config) = 'object',
                                   'catalog_valid', t.configuration IS NULL
                                       OR jsonb_typeof(t.configuration) IN ('object', 'null'),
                                   'mcp', CASE WHEN t.source = 'mcp_server' THEN t.configuration ELSE NULL END
                               ) ORDER BY t.name) AS tool_rows
                        FROM agent_tools at
                        JOIN tools t ON t.id = at.tool_id AND (t.available = true AND t.archived_at IS NULL)
                        JOIN agents visible ON visible.id = at.agent_id AND visible.archived_at IS NULL
                        WHERE at.archived_at IS NULL GROUP BY at.agent_id
                ),
                kb_agg AS MATERIALIZED (
                        SELECT ak.agent_id, count(*) AS kb_count FROM agent_knowledge_bases ak
                        JOIN agents visible ON visible.id = ak.agent_id AND visible.archived_at IS NULL
                        WHERE ak.archived_at IS NULL GROUP BY ak.agent_id
                ),
                skill_agg AS MATERIALIZED (
                        SELECT sk.agent_id, count(*) AS skill_count FROM agent_skills sk
                        JOIN skills s ON s.id = sk.skill_id AND s.archived_at IS NULL AND s.available = true
                        JOIN agents visible ON visible.id = sk.agent_id AND visible.archived_at IS NULL
                        WHERE sk.archived_at IS NULL GROUP BY sk.agent_id
                ),
                child_agg AS MATERIALIZED (
                        SELECT rel.parent_id, array_agg(child.name ORDER BY rel.child_id) AS child_names
                        FROM agent_subagents rel
                        JOIN agents child ON child.id = rel.child_id AND child.archived_at IS NULL
                        JOIN agents visible ON visible.id = rel.parent_id AND visible.archived_at IS NULL
                        WHERE rel.archived_at IS NULL GROUP BY rel.parent_id
                ),
                parent_agg AS MATERIALIZED (
                        SELECT rel.child_id, array_agg(rel.parent_id ORDER BY rel.parent_id) AS parent_ids
                        FROM agent_subagents rel
                        JOIN agents parent ON parent.id = rel.parent_id AND parent.archived_at IS NULL
                        WHERE rel.archived_at IS NULL GROUP BY rel.child_id
                )
                SELECT a.id, a.revision, a.name, a.description, a.icon, a.is_system_agent,
                       a.llm_config, a.memory_policy, a.prompt_chips,
                       a.kb_retrieval_options, a.max_turns, a.voice, a.style, a.verbosity,
                       a.keep_messages, a.created_by_user_id, a.sub_agent_count,
                       a.created_at, a.updated_at, a.archived_at IS NULL AS is_active, a.available,
                       CASE WHEN a.id = :detail_agent_id THEN a.additional_context
                            WHEN jsonb_typeof(a.additional_context) = 'object'
                            THEN '{}'::jsonb ELSE a.additional_context END AS additional_context,
                       CASE WHEN jsonb_typeof(a.extra_metadata) = 'object' THEN
                           (SELECT COALESCE(jsonb_object_agg(key, value), '{}'::jsonb)
                            FROM jsonb_each(a.extra_metadata)
                            WHERE key IN ('label', 'icon_color', 'require_approval')
                               OR (a.id = :detail_agent_id AND key IN ('animation_type', 'reply_mode')))
                           ELSE a.extra_metadata END AS metadata,
                       COALESCE(tool_agg.tool_rows, '[]'::jsonb) AS tool_rows,
                       COALESCE(kb_agg.kb_count, 0) AS kb_count,
                       COALESCE(skill_agg.skill_count, 0) AS skill_count,
                       COALESCE(child_agg.child_names, ARRAY[]::text[]) AS child_names,
                       COALESCE(parent_agg.parent_ids, ARRAY[]::text[]) AS parent_ids
                FROM agents a
                LEFT JOIN tool_agg ON tool_agg.agent_id = a.id
                LEFT JOIN kb_agg ON kb_agg.agent_id = a.id
                LEFT JOIN skill_agg ON skill_agg.agent_id = a.id
                LEFT JOIN child_agg ON child_agg.parent_id = a.id
                LEFT JOIN parent_agg ON parent_agg.child_id = a.id
                WHERE a.archived_at IS NULL
                ) catalog ORDER BY catalog.updated_at DESC, catalog.id DESC
            """


async def read_catalog_rows(
    detail_agent_id: str | None, *, session: AsyncSession | None = None
) -> tuple[Sequence[RowMapping], dict[str, str]]:
    """Run the projected catalog read and the display-name overrides read on one short lease.

    A caller's ``session`` is joined as is: its transaction, not a fresh REPEATABLE READ one, bounds both reads.
    """
    try:
        db = await get_database()
        async with session_scope(db, session) as read_session:
            if session is None:
                await read_session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            rows = (
                (await read_session.execute(text(_AGENT_CATALOG_SQL), {"detail_agent_id": detail_agent_id}))
                .mappings()
                .all()
            )
            if not any(row["name"] == MAIN_AGENT_NAME for row in rows):
                raise AgentRegistryUnavailable(
                    f"Invariant violation: required system agent '{MAIN_AGENT_NAME}' is missing or inactive.",
                    operation="list_active_agents",
                )
            overrides = await get_agent_display_name_overrides(session=read_session)
    except AgentRegistryUnavailable:
        raise
    except DATABASE_UNAVAILABLE_ERRORS as exc:
        raise AgentRegistryUnavailable(
            "Agent registry could not list active agents.",
            operation="list_active_agents",
        ) from exc
    return rows, overrides
