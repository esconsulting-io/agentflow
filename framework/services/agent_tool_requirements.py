"""Agent-owned tool requirements, independent of catalog origin and optional defaults."""

from collections.abc import Collection
from dataclasses import dataclass
import json
from typing import Any, Literal, cast

from sqlalchemy import text
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from framework.artifacts.defaults import get_artifact_defaults
from framework.knowledge.kb_capabilities import KB_CAPABILITY_TOOL_NAMES
from framework.logging.enhanced_logger import get_logger
from framework.services.agent_resource_tool_requirements import require_private_tools_stay_with_their_creator
from framework.services.execution_locks import acquire_locks, agent_lock_key, tool_lock_key
from framework.services.resource_dependencies import (
    ResourceGraph,
    ResourceKind,
    ResourceRef,
    dependency_rows,
    required_resource_names,
    resource_closure,
    resource_dependencies,
)
from framework.skills.validation import (
    validate_skill_required_artifacts,
    validate_skill_required_skills,
    validate_skill_required_tools,
)
from framework.tools.catalog import (
    ARTIFACT_CREATOR_TOOL_NAME,
    ARTIFACT_EDITOR_TOOL_NAMES,
    ARTIFACT_LOADER_TOOL_NAME,
    BASELINE_TOOL_LABELS,
    MCP_RESOURCE_TOOL_NAMES,
    SKILL_LOADER_TOOL_NAME,
    baseline_tool_exclusions_view,
)
from framework.utils.db_session import session_scope

SUB_AGENT_CONTROL_TOOL_NAMES = (
    "message_agent",
    "get_agent_progress",
    "stop_agent",
    "message_sub_agent",
    "get_sub_agent_progress",
    "stop_sub_agent",
)
PARENT_AGENT_TOOL_NAMES = ("message_agent", "message_parent", "wait_for_event")

REQUIREMENT_CONFIG_KEY = "_managed_by_tool_requirement"
USER_DISABLED_CONFIG_KEY = "_user_disabled_before_requirement"

logger = get_logger()


class RequiredResourceError(ValueError):
    """Removing a resource would break a capability the agent still selects (HTTP 409)."""


class RequiredToolError(RequiredResourceError):
    """An agent capability requires a tool that cannot be removed or supplied."""


@dataclass(frozen=True)
class ToolRequirement:
    name: str
    tool_id: str | None
    reasons: tuple[str, ...]


async def read_skill_dependency_graph(session: AsyncSession) -> ResourceGraph:
    """Code edges plus every active skill row's ``required_skills`` edges (one bounded read).

    Catalog responses report a tool's or artifact's skill closure from this
    graph; a skill row's own tool and artifact requirements are reported on the
    skill itself.
    """
    graph = resource_dependencies()
    rows = await session.execute(
        text("SELECT name, required_skills FROM skills WHERE archived_at IS NULL AND required_skills <> '[]'::jsonb")
    )
    for row in rows:
        graph.setdefault(("skill", row.name), set()).update(
            ("skill", name) for name in validate_skill_required_skills(row.required_skills)
        )
    return graph


async def read_resource_graph(session: AsyncSession) -> ResourceGraph:
    """Code edges plus every active skill row's editable tool/artifact/skill edges (one bounded read)."""
    graph = resource_dependencies()
    rows = await session.execute(
        text("SELECT name, required_tools, required_artifacts, required_skills FROM skills WHERE archived_at IS NULL")
    )
    for row in rows:
        edges = graph.setdefault(("skill", row.name), set())
        edges.update(("tool", name) for name in validate_skill_required_tools(row.required_tools))
        edges.update(("artifact", name) for name in validate_skill_required_artifacts(row.required_artifacts))
        edges.update(("skill", name) for name in validate_skill_required_skills(row.required_skills))
    return graph


async def require_resource_not_included(
    session: AsyncSession, agent_id: str, kind: Literal["skill", "artifact"], name: str
) -> None:
    """Reject removing an explicit skill/artifact that another selection of the agent still includes.

    Removing such a root would be inert (the graph keeps composing it), so a
    single-resource removal names the owners instead of pretending to succeed.
    """
    graph = await read_resource_graph(session)
    rows = await session.execute(
        text("""
            SELECT 'tool' AS kind, t.name FROM agent_tools a JOIN tools t ON t.id = a.tool_id
            WHERE a.agent_id = :agent_id AND a.archived_at IS NULL AND (t.available = true AND t.archived_at IS NULL)
              AND (a.assignment_source <> 'system_default'
                   OR a.config->>'_managed_by_tool_requirement' IS DISTINCT FROM 'true')
            UNION ALL
            SELECT 'skill', s.name FROM agent_skills a JOIN skills s ON s.id = a.skill_id
            WHERE a.agent_id = :agent_id AND a.archived_at IS NULL AND s.archived_at IS NULL
            UNION ALL
            SELECT 'artifact', r.name FROM agent_artifacts a JOIN artifacts r ON r.id = a.artifact_id
            WHERE a.agent_id = :agent_id AND a.archived_at IS NULL AND r.archived_at IS NULL
        """),
        {"agent_id": agent_id},
    )
    target: ResourceRef = (kind, name)
    owners = sorted(
        f"{row.kind} '{row.name}'"
        for row in rows
        if (row.kind, row.name) != target and target in resource_closure({(row.kind, row.name)}, graph)
    )
    if owners:
        raise RequiredResourceError(f"{kind.title()} '{name}' is required by {', '.join(owners)}")


async def resource_consumer_agent_ids(session: AsyncSession, kind: ResourceKind, name: str) -> list[str]:
    """Find direct and graph owners, including a just-archived root."""
    graph = await read_resource_graph(session)
    owners = [
        {"kind": kind, "name": name},
        *[
            {"kind": owner_kind, "name": owner_name}
            for owner_kind, owner_name in graph
            if name in required_resource_names(owner_kind, owner_name, kind, graph=graph)
        ],
    ]
    return list(
        (
            await session.execute(
                text(
                    "WITH owners AS (SELECT kind, name FROM jsonb_to_recordset(CAST(:owners AS jsonb)) "
                    "AS owner(kind text, name text)), consumers AS ("
                    "SELECT a.agent_id FROM agent_tools a JOIN tools t ON t.id = a.tool_id "
                    "JOIN owners o ON o.kind = 'tool' AND o.name = t.name WHERE a.archived_at IS NULL "
                    "UNION SELECT a.agent_id FROM agent_artifacts a JOIN artifacts r ON r.id = a.artifact_id "
                    "JOIN owners o ON o.kind = 'artifact' AND o.name = r.name WHERE a.archived_at IS NULL "
                    "UNION SELECT a.agent_id FROM agent_skills a JOIN skills s ON s.id = a.skill_id "
                    "JOIN owners o ON o.kind = 'skill' AND o.name = s.name WHERE a.archived_at IS NULL) "
                    "SELECT c.agent_id FROM consumers c JOIN agents a ON a.id = c.agent_id "
                    "ORDER BY c.agent_id"
                ),
                {"owners": json.dumps(owners)},
            )
        ).scalars()
    )


async def sync_agents_for_tool_skill(db: Any, skill_name: str, *, session: AsyncSession | None = None) -> None:
    """Converge direct and indirect consumers in one caller-owned transaction."""
    owns_session = session is None
    async with session_scope(db, session) as scoped_session:
        agent_ids = await resource_consumer_agent_ids(scoped_session, "skill", skill_name)
        await sync_agent_tool_requirements(db, agent_ids=agent_ids, session=scoped_session)
        if owns_session:
            await scoped_session.commit()


async def get_agent_tool_requirements(
    session: AsyncSession,
    agent_ids: Collection[str] | None = None,
    *,
    proposed_skill_tools: tuple[str, list[str]] | None = None,
) -> dict[str, dict[str, ToolRequirement]]:
    """Read explicit owners, including inactive ones; tenant scans target active agents."""
    if agent_ids is not None and not agent_ids:
        return {}

    non_authored = {spec.name for spec in get_artifact_defaults() if not spec.llm_authored}
    rows = await session.execute(
        text("""
            WITH RECURSIVE targets AS (
                SELECT id, name AS agent_name FROM agents
                WHERE (CAST(:agent_ids AS text[]) IS NULL AND archived_at IS NULL)
                   OR id = ANY(CAST(:agent_ids AS text[]))
            ), dependencies AS (
                SELECT owner_kind, owner, kind, name, reason
                FROM jsonb_to_recordset(CAST(:dependencies AS jsonb))
                    AS edge(owner_kind text, owner text, kind text, name text, reason text)
                UNION
                SELECT 'skill', s.name, 'tool', required.name, 'Skill: ' || s.name
                FROM skills s CROSS JOIN LATERAL jsonb_array_elements_text(
                    CASE WHEN s.name = :edited_skill THEN CAST(:proposed_tools AS jsonb) ELSE s.required_tools END
                ) required(name)
                WHERE s.archived_at IS NULL
                UNION
                SELECT 'skill', s.name, 'artifact', required.name, 'Skill: ' || s.name
                FROM skills s CROSS JOIN LATERAL jsonb_array_elements_text(s.required_artifacts) required(name)
                WHERE s.archived_at IS NULL
                UNION
                SELECT 'skill', s.name, 'skill', required.name, 'Skill: ' || s.name
                FROM skills s CROSS JOIN LATERAL jsonb_array_elements_text(s.required_skills) required(name)
                WHERE s.archived_at IS NULL
                UNION
                SELECT 'skill', name, 'tool', :skill_loader, 'Skills' FROM skills WHERE archived_at IS NULL
                UNION
                SELECT 'artifact', a.name, 'tool', authoring.name, 'Artifacts'
                FROM artifacts a CROSS JOIN unnest(CAST(:artifact_authoring AS text[])) authoring(name)
                WHERE a.archived_at IS NULL AND a.name <> ALL(CAST(:non_authored AS text[]))
                UNION
                SELECT 'artifact', name, 'tool', :artifact_creator, 'Artifact templates' FROM artifacts
                WHERE archived_at IS NULL AND mdx_source IS NOT NULL AND example_data IS NOT NULL
                UNION
                SELECT 'tool', t.name, 'tool', reader.name, 'MCP servers'
                FROM tools t CROSS JOIN unnest(CAST(:mcp_readers AS text[])) reader(name)
                WHERE t.source = 'mcp_server' AND (t.available = true AND t.archived_at IS NULL)
            ), agent_requirements AS (
                SELECT a.id AS agent_id, baseline.name, baseline.reason
                FROM targets a CROSS JOIN jsonb_to_recordset(CAST(:baseline AS jsonb)) baseline(name text, reason text)
                WHERE NOT EXISTS (
                    SELECT 1 FROM jsonb_to_recordset(CAST(:baseline_exclusions AS jsonb))
                        AS excluded(agent_name text, tool text)
                    WHERE excluded.agent_name = a.agent_name AND excluded.tool = baseline.name
                )
                UNION ALL
                SELECT a.id, name, 'Knowledge bases'
                FROM targets a CROSS JOIN unnest(CAST(:kb_tools AS text[])) required(name)
                WHERE EXISTS (
                    SELECT 1 FROM agent_knowledge_bases r JOIN knowledge_bases kb ON kb.id = r.knowledge_base_id
                    WHERE r.agent_id = a.id AND r.archived_at IS NULL AND kb.available = true
                )
                UNION ALL
                SELECT a.id, name, 'Sub-agents'
                FROM targets a CROSS JOIN unnest(CAST(:sub_agent_tools AS text[])) required(name)
                WHERE EXISTS (SELECT 1 FROM agent_subagents r JOIN agents child ON child.id = r.child_id
                              WHERE r.parent_id = a.id AND r.archived_at IS NULL AND child.archived_at IS NULL)
                UNION ALL
                SELECT a.id, name, 'Parent agents' FROM targets a
                CROSS JOIN unnest(CAST(:parent_tools AS text[])) required(name)
                WHERE EXISTS (SELECT 1 FROM agent_subagents r JOIN agents parent ON parent.id = r.parent_id
                              WHERE r.child_id = a.id AND r.archived_at IS NULL AND parent.archived_at IS NULL)
                UNION ALL
                SELECT a.id, reader.name, 'MCP servers' FROM targets a
                CROSS JOIN unnest(CAST(:mcp_readers AS text[])) reader(name)
                WHERE EXISTS (SELECT 1 FROM agent_mcp_servers assignment JOIN mcp_servers server
                    ON server.id = assignment.server_id WHERE assignment.agent_id = a.id
                    AND assignment.archived_at IS NULL AND server.available)
            ), roots AS (
                SELECT agent_id, 'tool'::text AS kind, name, reason,
                       'agent'::text AS root_kind, reason AS root_name FROM agent_requirements
                UNION ALL
                SELECT a.id, 'tool', t.name, 'Selected tool', 'tool', t.name
                FROM targets a JOIN agent_tools r ON r.agent_id = a.id AND r.archived_at IS NULL
                JOIN tools t ON t.id = r.tool_id AND (t.available = true AND t.archived_at IS NULL)
                WHERE r.assignment_source <> 'system_default'
                   OR r.config->>'_managed_by_tool_requirement' IS DISTINCT FROM 'true'
                UNION ALL
                SELECT a.id, 'skill', s.name, 'Selected skill', 'skill', s.name
                FROM targets a JOIN agent_skills r ON r.agent_id = a.id AND r.archived_at IS NULL
                JOIN skills s ON s.id = r.skill_id AND s.archived_at IS NULL AND s.available = true
                UNION ALL
                SELECT a.id, 'artifact', artifact.name, 'Selected artifact', 'artifact', artifact.name
                FROM targets a JOIN agent_artifacts r ON r.agent_id = a.id AND r.archived_at IS NULL
                JOIN artifacts artifact ON artifact.id = r.artifact_id
                    AND artifact.archived_at IS NULL AND artifact.available = true
            ), expanded AS (
                SELECT * FROM roots
                UNION
                SELECT r.agent_id, edge.kind, edge.name, edge.reason, r.root_kind, r.root_name
                FROM expanded r JOIN dependencies edge ON edge.owner_kind = r.kind AND edge.owner = r.name
            )
            SELECT r.agent_id, r.name, t.id::text AS tool_id,
                   array_agg(DISTINCT r.reason ORDER BY r.reason) AS reasons
            FROM expanded r LEFT JOIN tools t ON t.name = r.name
            WHERE r.kind = 'tool' AND NOT (r.root_kind = 'tool' AND r.root_name = r.name)
            GROUP BY r.agent_id, r.name, t.id ORDER BY r.agent_id, r.name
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
            "baseline_exclusions": json.dumps(
                [
                    {"agent_name": agent_name, "tool": tool_name}
                    for agent_name, excluded in baseline_tool_exclusions_view.get().items()
                    for tool_name in sorted(excluded)
                ]
            ),
            "edited_skill": proposed_skill_tools[0] if proposed_skill_tools is not None else None,
            "proposed_tools": json.dumps(proposed_skill_tools[1]) if proposed_skill_tools is not None else None,
            "dependencies": json.dumps(dependency_rows()),
            "non_authored": sorted(non_authored),
            "skill_loader": SKILL_LOADER_TOOL_NAME,
            "artifact_authoring": [ARTIFACT_LOADER_TOOL_NAME, *ARTIFACT_EDITOR_TOOL_NAMES],
            "artifact_creator": ARTIFACT_CREATOR_TOOL_NAME,
            "mcp_readers": list(MCP_RESOURCE_TOOL_NAMES),
            "kb_tools": list(KB_CAPABILITY_TOOL_NAMES),
            "sub_agent_tools": list(SUB_AGENT_CONTROL_TOOL_NAMES),
            "parent_tools": list(PARENT_AGENT_TOOL_NAMES),
        },
    )
    result: dict[str, dict[str, ToolRequirement]] = (
        {agent_id: {} for agent_id in agent_ids} if agent_ids is not None else {}
    )
    for row in rows:
        result.setdefault(row.agent_id, {})[row.name] = ToolRequirement(row.name, row.tool_id, tuple(row.reasons))
    return result


async def preview_skill_tool_grants(
    session: AsyncSession, skill_name: str, required_tools: list[str]
) -> list[tuple[str, str, list[str]]]:
    """Compare proposed requirements with active assignments in the caller's read snapshot."""
    consumers = await resource_consumer_agent_ids(session, "skill", skill_name)
    if not consumers:
        return []
    proposed = await get_agent_tool_requirements(session, consumers, proposed_skill_tools=(skill_name, required_tools))
    active = await ToolGrantChanges.active_tools(session, consumers)
    agents = await session.execute(
        text("SELECT id, name FROM agents WHERE id = ANY(CAST(:ids AS text[])) ORDER BY name, id"), {"ids": consumers}
    )
    changes = []
    for agent_id, agent_name in agents:
        added = sorted(r.name for r in proposed[agent_id].values() if r.tool_id and (agent_id, r.tool_id) not in active)
        if added:
            changes.append((agent_id, agent_name, added))
    return changes


async def _make_required_tools_available(session: AsyncSession, names: list[str]) -> None:
    """Let a required capability override a tenant-wide tool opt-out, as it overrides an agent-level one.

    Write paths refuse to create this conflict (making a required tool unavailable and
    selecting a resource whose tool is unavailable are both 409s), so it reaches a
    tenant only through a release that adds a requirement edge to a tool the
    tenant had made unavailable. Archived tools stay missing.
    """
    made_available = sorted(
        (
            await session.execute(
                text("""
                    UPDATE tools SET available = true, updated_at = CURRENT_TIMESTAMP
                    WHERE name = ANY(CAST(:names AS text[])) AND available = false AND archived_at IS NULL
                    RETURNING name
                """),
                {"names": names},
            )
        ).scalars()
    )
    if made_available:
        logger.warning(
            f"Made unavailable tools that agent capabilities require available: {', '.join(made_available)}",
            event="required_tool_opt_out_overridden",
            data={"tools": made_available},
        )


@dataclass
class ToolGrantChanges:
    """Net capability changes across all convergence calls in one catalog transaction."""

    added: set[tuple[str, str]]
    removed: set[tuple[str, str]]

    @classmethod
    def track(cls, session: AsyncSession) -> None:
        session.info["catalog_tool_grant_changes"] = cls(set(), set())

    @classmethod
    def take(cls, session: AsyncSession) -> "ToolGrantChanges | None":
        return session.info.pop("catalog_tool_grant_changes", None)

    @staticmethod
    async def active_tools(session: AsyncSession, agent_ids: Collection[str]) -> set[tuple[str, str]]:
        # Mutations hold assignment locks. A read-only preview uses a repeatable-read snapshot.
        result = await session.execute(
            text("""
            SELECT agent_id, tool_id::text FROM agent_tools
            WHERE agent_id = ANY(CAST(:agent_ids AS text[])) AND archived_at IS NULL
        """),
            {"agent_ids": list(agent_ids)},
        )
        return {(row.agent_id, row.tool_id) for row in result}

    def update(self, grants: set[tuple[str, str]], revocations: set[tuple[str, str]]) -> None:
        restored = grants & self.removed
        withdrawn = revocations & self.added
        self.added.difference_update(withdrawn)
        self.removed.difference_update(restored)
        self.added.update(grants - restored)
        self.removed.update(revocations - withdrawn)


async def sync_agent_tool_requirements(
    db: Any, *, agent_ids: Collection[str] | None = None, session: AsyncSession | None = None
) -> int:
    """Converge grants atomically, retaining explicit selections and prior opt-outs.

    Required capabilities override a prior tool opt-out only while required.
    That opt-out is restored when its final requirement disappears. Existing
    explicit active grants are never adopted, so removing a resource cannot
    delete a tool the user independently selected.

    Tenant convergence (``agent_ids=None``) also re-enables tools the tenant
    disabled before a capability required them; targeted writes reject them.
    """
    if session is None:
        async with session_scope(db, None) as owned:
            changed = await sync_agent_tool_requirements(db, agent_ids=agent_ids, session=owned)
            await owned.commit()
            return changed
    tenant_convergence = agent_ids is None
    if agent_ids is None:
        agent_ids = list((await session.execute(text("SELECT id FROM agents WHERE archived_at IS NULL"))).scalars())
    if not agent_ids:
        return 0
    await acquire_locks(session, [agent_lock_key(agent_id) for agent_id in agent_ids])
    requirements = await get_agent_tool_requirements(session, agent_ids)
    names = sorted({name for tools in requirements.values() for name in tools})
    await acquire_locks(session, [tool_lock_key(name) for name in names])
    if tenant_convergence:
        await _make_required_tools_available(session, names)
    available = set(
        (
            await session.execute(
                text(
                    "SELECT name FROM tools WHERE available = true AND archived_at IS NULL "
                    "AND name = ANY(CAST(:names AS text[]))"
                ),
                {"names": names},
            )
        ).scalars()
    )
    missing = sorted(set(names) - available)
    if missing:
        raise RequiredToolError(f"Required tools are missing or unavailable: {', '.join(missing)}")
    grants = [
        {"agent_id": agent_id, "tool_id": r.tool_id, "reasons": list(r.reasons)}
        for agent_id, tools in requirements.items()
        for r in tools.values()
    ]
    await require_private_tools_stay_with_their_creator(session, [(g["agent_id"], g["tool_id"]) for g in grants])
    params = {"agent_ids": list(agent_ids), "grants": json.dumps(grants)}
    audit: ToolGrantChanges | None = session.info.get("catalog_tool_grant_changes")
    previous = await audit.active_tools(session, agent_ids) if audit is not None else set()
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
            UPDATE agent_tools at SET archived_at = COALESCE(at.archived_at, CURRENT_TIMESTAMP),
                assignment_source = 'user',
                config = at.config - '_managed_by_tool_requirement' - '_managed_by_kb_capability'
                                   - '_user_disabled_before_requirement' - '_required_by',
                updated_at = CURRENT_TIMESTAMP
            WHERE {obsolete} AND at.config->>'_user_disabled_before_requirement' = 'true'
        """),  # noqa: S608  # QRY-5[literal-fragment]: obsolete is a fixed predicate literal defined above; values bound
        params,
    )
    # Hard delete on purpose: these grants were system-managed by a requirement, not user data (CQ-093).
    await session.execute(
        text(f"DELETE FROM agent_tools at WHERE {obsolete}"),  # noqa: S608  # QRY-5[literal-fragment]: obsolete is a fixed predicate literal
        params,
    )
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
            INSERT INTO agent_tools (agent_id, tool_id, config, assignment_source)
            SELECT r.agent_id, r.tool_id,
                   jsonb_build_object('_managed_by_tool_requirement', true, '_required_by', r.reasons),
                   'system_default'
            FROM jsonb_to_recordset(CAST(:grants AS jsonb)) AS r(agent_id text, tool_id uuid, reasons jsonb)
            ON CONFLICT (agent_id, tool_id) DO UPDATE SET
                archived_at = NULL,
                assignment_source = CASE WHEN agent_tools.archived_at IS NOT NULL THEN 'system_default'
                                         ELSE agent_tools.assignment_source END,
                config = (agent_tools.config - '_managed_by_kb_capability' - 'disabled_reason')
                    || jsonb_build_object('_required_by', EXCLUDED.config->'_required_by')
                    || CASE WHEN agent_tools.archived_at IS NOT NULL
                                  OR (agent_tools.assignment_source = 'system_default'
                                      AND agent_tools.config->>'_managed_by_kb_capability' = 'true')
                            THEN jsonb_build_object('_managed_by_tool_requirement', true) ELSE '{}'::jsonb END
                    || CASE WHEN agent_tools.assignment_source = 'user' AND agent_tools.archived_at IS NOT NULL
                            THEN jsonb_build_object('_user_disabled_before_requirement', true) ELSE '{}'::jsonb END,
                updated_at = CURRENT_TIMESTAMP
            WHERE agent_tools.archived_at IS NOT NULL
               OR agent_tools.config->>'_managed_by_kb_capability' = 'true'
               OR agent_tools.config->'_required_by' IS DISTINCT FROM EXCLUDED.config->'_required_by'
        """),
        params,
    )
    if audit is not None:
        current = await audit.active_tools(session, agent_ids)
        audit.update(current - previous, previous - current)
    return cast(CursorResult[Any], result).rowcount or 0  # stub: AsyncSession.execute drops CursorResult
