"""Agent-owned tool requirements, independent of catalog origin and optional defaults."""

from collections.abc import Collection
from dataclasses import dataclass
import json
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from framework.services.execution_guard import acquire_locks, agent_lock_key, tool_lock_key
from framework.skills.catalog import required_skill_names
from framework.tools.catalog import BASELINE_TOOL_LABELS, TOOL_COMPANIONS, TOOL_REQUIRED_SKILLS

REQUIREMENT_CONFIG_KEY = "_managed_by_tool_requirement"
USER_DISABLED_CONFIG_KEY = "_user_disabled_before_requirement"


class RequiredToolError(ValueError):
    """An agent capability requires a tool that cannot be removed or supplied."""


@dataclass(frozen=True)
class ToolRequirement:
    name: str
    tool_id: str | None
    reasons: tuple[str, ...]


async def sync_agents_for_tool_skill(db: Any, skill_name: str) -> None:
    """Converge indirect consumers after a tool playbook's requirements change."""
    owners = [
        owner for owner, skills in TOOL_REQUIRED_SKILLS.items() if skill_name in required_skill_names(set(skills))
    ]
    if not owners:
        return
    async with db.async_session_factory() as session:
        agent_ids = list(
            (
                await session.execute(
                    text(
                        "SELECT DISTINCT a.agent_id FROM agent_tools a JOIN tools t ON t.id = a.tool_id "
                        "WHERE a.is_active = true AND t.is_active = true AND t.name = ANY(CAST(:names AS text[]))"
                    ),
                    {"names": owners},
                )
            ).scalars()
        )
        await sync_agent_tool_requirements(db, agent_ids=agent_ids, session=session)
        await session.commit()


async def get_agent_tool_requirements(
    session: AsyncSession, agent_ids: Collection[str] | None = None
) -> dict[str, dict[str, ToolRequirement]]:
    """Read every requirement for a set of agents in one set-based query."""
    if agent_ids is not None and not agent_ids:
        return {}
    rows = await session.execute(
        text("""
            WITH RECURSIVE targets AS (
                SELECT id FROM agents
                WHERE is_active = true
                  AND (CAST(:agent_ids AS text[]) IS NULL OR id = ANY(CAST(:agent_ids AS text[])))
            ), tool_dependencies AS (
                SELECT companion.owner, companion.name, 'Tool: ' || companion.owner AS reason
                FROM jsonb_to_recordset(CAST(:companions AS jsonb)) AS companion(owner text, name text)
                UNION ALL
                SELECT dependency.owner, required.name, 'Skill: ' || s.name
                FROM jsonb_to_recordset(CAST(:skill_dependencies AS jsonb)) AS dependency(owner text, name text)
                JOIN skills s ON s.name = dependency.name AND s.is_active = true
                CROSS JOIN LATERAL jsonb_array_elements_text(s.required_tools) AS required(name)
                WHERE required.name <> dependency.owner
                UNION ALL
                SELECT t.name, names.name, 'MCP tools'
                FROM tools t CROSS JOIN unnest(ARRAY['list_mcp_resources', 'read_mcp_resource']) AS names(name)
                WHERE t.source = 'mcp_server' AND t.is_active = true
            ), requirements AS (
                SELECT a.id AS agent_id, baseline.name, baseline.reason
                FROM targets a CROSS JOIN jsonb_to_recordset(CAST(:baseline AS jsonb))
                    AS baseline(name text, reason text)
                UNION ALL
                SELECT a.id, dependency.name, dependency.reason
                FROM targets a JOIN agent_tools r ON r.agent_id = a.id AND r.is_active = true
                JOIN tools t ON t.id = r.tool_id AND t.is_active = true
                JOIN tool_dependencies dependency ON dependency.owner = t.name
                WHERE r.assignment_source <> 'system_default'
                   OR r.config->>'_managed_by_tool_requirement' IS DISTINCT FROM 'true'
                UNION ALL
                SELECT a.id, names.name, 'Knowledge bases'
                FROM targets a CROSS JOIN unnest(ARRAY['retrieval', 'read_kb_document']) AS names(name)
                WHERE EXISTS (
                    SELECT 1 FROM agent_knowledge_bases r WHERE r.agent_id = a.id AND r.is_active = true
                )
                UNION ALL
                SELECT a.id, 'load_skill', 'Skills'
                FROM targets a WHERE EXISTS (
                    SELECT 1 FROM agent_skills r WHERE r.agent_id = a.id AND r.is_active = true
                )
                UNION ALL
                SELECT a.id, required.name, 'Skill: ' || s.name
                FROM targets a JOIN agent_skills r ON r.agent_id = a.id AND r.is_active = true
                JOIN skills s ON s.id = r.skill_id AND s.is_active = true
                CROSS JOIN LATERAL jsonb_array_elements_text(s.required_tools) AS required(name)
                UNION ALL
                SELECT a.id, 'load_artifact_spec', 'Artifacts'
                FROM targets a WHERE EXISTS (
                    SELECT 1 FROM agent_artifacts r WHERE r.agent_id = a.id AND r.is_active = true
                )
                UNION ALL
                SELECT a.id, names.name, 'Sub-agents'
                FROM targets a CROSS JOIN unnest(
                    ARRAY['message_sub_agent', 'get_sub_agent_progress', 'stop_sub_agent']
                ) AS names(name)
                WHERE EXISTS (
                    SELECT 1 FROM agent_subagents r JOIN agents child ON child.id = r.child_id
                    WHERE r.parent_id = a.id AND r.is_active = true AND child.is_active = true
                )
                UNION ALL
                SELECT a.id, 'message_parent', 'Parent agents'
                FROM targets a WHERE EXISTS (
                    SELECT 1 FROM agent_subagents r JOIN agents parent ON parent.id = r.parent_id
                    WHERE r.child_id = a.id AND r.is_active = true AND parent.is_active = true
                )
            ), expanded_requirements AS (
                SELECT agent_id, name, reason FROM requirements
                UNION
                SELECT r.agent_id, dependency.name, dependency.reason
                FROM expanded_requirements r JOIN tool_dependencies dependency ON dependency.owner = r.name
            )
            SELECT r.agent_id, r.name, t.id::text AS tool_id,
                   array_agg(DISTINCT r.reason ORDER BY r.reason) AS reasons
            FROM expanded_requirements r LEFT JOIN tools t ON t.name = r.name
            GROUP BY r.agent_id, r.name, t.id
            ORDER BY r.agent_id, r.name
        """),
        {
            "agent_ids": list(agent_ids) if agent_ids is not None else None,
            "baseline": json.dumps(
                [
                    {"name": name, "reason": reason}
                    for name, reasons in BASELINE_TOOL_LABELS.items()
                    for reason in reasons
                ]
            ),
            "companions": json.dumps(
                [{"owner": owner, "name": name} for owner, names in TOOL_COMPANIONS.items() for name in names]
            ),
            "skill_dependencies": json.dumps(
                [
                    {"owner": owner, "name": name}
                    for owner, skills in TOOL_REQUIRED_SKILLS.items()
                    for name in required_skill_names(set(skills))
                ]
            ),
        },
    )
    result: dict[str, dict[str, ToolRequirement]] = (
        {agent_id: {} for agent_id in agent_ids} if agent_ids is not None else {}
    )
    for row in rows:
        result.setdefault(row.agent_id, {})[row.name] = ToolRequirement(row.name, row.tool_id, tuple(row.reasons))
    return result


async def sync_agent_tool_requirements(
    db: Any, *, agent_ids: Collection[str] | None = None, session: AsyncSession | None = None
) -> int:
    """Converge grants atomically, retaining explicit selections and prior opt-outs.

    Required capabilities override a prior tool opt-out only while required.
    That opt-out is restored when its final requirement disappears. Existing
    explicit active grants are never adopted, so removing a resource cannot
    delete a tool the user independently selected.
    """
    if session is None:
        async with db.async_session_factory() as owned:
            changed = await sync_agent_tool_requirements(db, agent_ids=agent_ids, session=owned)
            await owned.commit()
            return changed
    if agent_ids is None:
        agent_ids = list((await session.execute(text("SELECT id FROM agents WHERE is_active = true"))).scalars())
    if not agent_ids:
        return 0
    await acquire_locks(session, [agent_lock_key(agent_id) for agent_id in agent_ids])
    requirements = await get_agent_tool_requirements(session, agent_ids)
    names = sorted({name for tools in requirements.values() for name in tools})
    await acquire_locks(session, [tool_lock_key(name) for name in names])
    available = set(
        (
            await session.execute(
                text("SELECT name FROM tools WHERE is_active = true AND name = ANY(CAST(:names AS text[]))"),
                {"names": names},
            )
        ).scalars()
    )
    missing = sorted(set(names) - available)
    if missing:
        raise RequiredToolError(f"Required tools are missing or disabled: {', '.join(missing)}")
    grants = [
        {"agent_id": agent_id, "tool_id": r.tool_id, "reasons": list(r.reasons)}
        for agent_id, tools in requirements.items()
        for r in tools.values()
    ]
    params = {"agent_ids": list(agent_ids), "grants": json.dumps(grants)}
    # Restore an earlier explicit opt-out before deleting the remaining implicit
    # grants. The old KB marker is adopted during this same reconciliation.
    obsolete = """
        at.agent_id = ANY(CAST(:agent_ids AS text[]))
        AND at.assignment_source = 'system_default'
        AND (at.config->>'_managed_by_tool_requirement' = 'true'
             OR at.config->>'_managed_by_kb_capability' = 'true')
        AND NOT EXISTS (
            SELECT 1 FROM jsonb_to_recordset(CAST(:grants AS jsonb)) AS r(agent_id text, tool_id uuid)
            WHERE r.agent_id = at.agent_id AND r.tool_id = at.tool_id
        )
    """
    await session.execute(
        text(f"""
            UPDATE agent_tools at SET is_active = false, assignment_source = 'user',
                config = at.config - '_managed_by_tool_requirement' - '_managed_by_kb_capability'
                                   - '_user_disabled_before_requirement' - '_required_by',
                updated_at = CURRENT_TIMESTAMP
            WHERE {obsolete} AND at.config->>'_user_disabled_before_requirement' = 'true'
        """),
        params,
    )
    await session.execute(text(f"DELETE FROM agent_tools at WHERE {obsolete}"), params)
    await session.execute(
        text("""
            UPDATE agent_tools at SET config = at.config - '_required_by', updated_at = CURRENT_TIMESTAMP
            WHERE at.agent_id = ANY(CAST(:agent_ids AS text[])) AND at.config ? '_required_by'
              AND NOT EXISTS (
                  SELECT 1 FROM jsonb_to_recordset(CAST(:grants AS jsonb)) AS r(agent_id text, tool_id uuid)
                  WHERE r.agent_id = at.agent_id AND r.tool_id = at.tool_id
              )
        """),
        params,
    )
    result = await session.execute(
        text("""
            INSERT INTO agent_tools (agent_id, tool_id, config, is_active, assignment_source)
            SELECT r.agent_id, r.tool_id,
                   jsonb_build_object('_managed_by_tool_requirement', true, '_required_by', r.reasons),
                   true, 'system_default'
            FROM jsonb_to_recordset(CAST(:grants AS jsonb)) AS r(agent_id text, tool_id uuid, reasons jsonb)
            ON CONFLICT (agent_id, tool_id) DO UPDATE SET
                is_active = true,
                assignment_source = CASE WHEN NOT agent_tools.is_active THEN 'system_default'
                                         ELSE agent_tools.assignment_source END,
                config = (agent_tools.config - '_managed_by_kb_capability' - 'disabled_reason')
                    || jsonb_build_object('_required_by', EXCLUDED.config->'_required_by')
                    || CASE WHEN NOT agent_tools.is_active
                                  OR (agent_tools.assignment_source = 'system_default'
                                      AND agent_tools.config->>'_managed_by_kb_capability' = 'true')
                            THEN jsonb_build_object('_managed_by_tool_requirement', true) ELSE '{}'::jsonb END
                    || CASE WHEN agent_tools.assignment_source = 'user' AND NOT agent_tools.is_active
                            THEN jsonb_build_object('_user_disabled_before_requirement', true) ELSE '{}'::jsonb END,
                updated_at = CURRENT_TIMESTAMP
            WHERE NOT agent_tools.is_active
               OR agent_tools.config->>'_managed_by_kb_capability' = 'true'
               OR agent_tools.config->'_required_by' IS DISTINCT FROM EXCLUDED.config->'_required_by'
        """),
        params,
    )
    return result.rowcount or 0
