"""Preserve user settings and approval requirements when agent coordination tools are renamed."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import text

from agentflow_core.database.connection import tenant_write_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


async def converge_agent_control_approvals(*, session: AsyncSession | None = None) -> int:
    """Carry the strictest existing approval into a seed-owned canonical assignment, preserving user choices.

    Direct replay entries retain their settings. Explicit canonical choices win; one-to-one renames inherit
    earlier user choices, and consolidated messaging retains the strictest earlier approval requirement.
    """
    async with tenant_write_scope(session) as scoped:
        copied = await scoped.execute(
            text("""
            UPDATE agent_tools current SET
                config = current.config || jsonb_strip_nulls(jsonb_build_object(
                    'require_approval', legacy.configuration->'require_approval',
                    'approval_timeout', legacy.configuration->'approval_timeout')) || old.config,
                archived_at = old.archived_at, assignment_source = 'user', updated_at = CURRENT_TIMESTAMP
            FROM agent_tools old, tools legacy, tools canonical,
                (VALUES ('get_sub_agent_progress', 'get_agent_progress'), ('stop_sub_agent', 'stop_agent'))
                AS names(legacy_name, canonical_name)
            WHERE old.tool_id = legacy.id AND legacy.name = names.legacy_name AND legacy.source = 'system'
              AND current.tool_id = canonical.id AND canonical.name = names.canonical_name
              AND canonical.source = 'system'
              AND current.agent_id = old.agent_id AND old.assignment_source = 'user'
              AND current.assignment_source = 'system_default'
            RETURNING current.agent_id
        """)
        )
        changed = await scoped.execute(
            text("""
            WITH names(legacy_name, canonical_name) AS (
                VALUES ('message_parent', 'message_agent'), ('message_sub_agent', 'message_agent'),
                    ('get_sub_agent_progress', 'get_agent_progress'), ('stop_sub_agent', 'stop_agent')
            ), prior AS (
                SELECT old.agent_id, names.canonical_name,
                    MIN(CASE WHEN old.config ? 'require_approval'
                        THEN (old.config->>'approval_timeout')::int
                        ELSE (legacy.configuration->>'approval_timeout')::int END) AS timeout
                FROM agent_tools old JOIN tools legacy ON legacy.id = old.tool_id
                JOIN names ON names.legacy_name = legacy.name
                WHERE legacy.source = 'system'
                  AND old.archived_at IS NULL
                  AND CASE WHEN old.config ? 'require_approval'
                        THEN old.config->'require_approval'
                        ELSE legacy.configuration->'require_approval' END = 'true'::jsonb
                GROUP BY old.agent_id, names.canonical_name
            )
            UPDATE agent_tools current SET
                config = current.config || jsonb_strip_nulls(jsonb_build_object(
                    'require_approval', true, 'approval_timeout', prior.timeout)),
                updated_at = CURRENT_TIMESTAMP
            FROM prior, tools canonical
            WHERE canonical.name = prior.canonical_name AND canonical.source = 'system'
              AND current.tool_id = canonical.id
              AND current.agent_id = prior.agent_id AND current.assignment_source = 'system_default'
              AND current.config->'require_approval' IS DISTINCT FROM 'true'::jsonb
            RETURNING current.agent_id
        """)
        )
        return len(copied.all()) + len(changed.all())
