"""Run-specific playbook composition without persistent skill grants."""

from sqlalchemy import text as sa_text

from framework.context.tool_context import get_auth_principal
from framework.execution.scoped_runtime import runtime_resource_is_enabled
from framework.skills.catalog import GOAL_SKILL_NAME, required_skill_names
from framework.skills.skill import Skill, _row_to_skill, list_skills
from framework.tools.catalog import TOOL_REQUIRED_SKILLS


async def list_runtime_skills(
    *,
    db,
    agent_id: str,
    scope: list[str] | None = None,
    goal_mode_active: bool = False,
    tool_names: frozenset[str] | None = None,
) -> list[Skill]:
    """Resolve assigned skills, their playbooks and active-goal guidance per run.

    Persistent assignments stay authoritative roots. Derived skills never create
    junction rows, and explicit per-call allowlists still narrow the catalog.
    """
    assigned = await list_skills(db=db, agent_id=agent_id, scope=scope)
    principal = get_auth_principal()
    assigned = [
        skill
        for skill in assigned
        if (goal_mode_active or skill.name != GOAL_SKILL_NAME)
        and runtime_resource_is_enabled(
            principal, resource_type="skill", resource_name=skill.name, resource_id=skill.id
        )
    ]
    names = {skill.name for skill in assigned}
    # Only independent tool assignments are roots. A creator supplied by a
    # skill must not re-grant that skill after policy removes its assignment.
    candidates = set(TOOL_REQUIRED_SKILLS) if tool_names is None else set(TOOL_REQUIRED_SKILLS) & tool_names
    for name in candidates & {tool for skill in assigned for tool in skill.required_tools}:
        names.update(TOOL_REQUIRED_SKILLS[name])
    if candidates:
        async with db.async_session_factory() as session:
            roots = await session.execute(
                sa_text(
                    "SELECT t.name FROM agent_tools a JOIN tools t ON t.id = a.tool_id "
                    "WHERE a.agent_id = :agent_id AND a.is_active = true AND t.is_active = true "
                    "AND t.name = ANY(CAST(:names AS text[])) "
                    "AND (a.assignment_source <> 'system_default' "
                    "OR a.config->>'_managed_by_tool_requirement' IS DISTINCT FROM 'true')"
                ),
                {"agent_id": agent_id, "names": sorted(candidates)},
            )
            for name in roots.scalars():
                if tool_names is None or name in tool_names:
                    names.update(TOOL_REQUIRED_SKILLS[name])
    if goal_mode_active:
        names.add(GOAL_SKILL_NAME)
    if not names:
        return []
    assigned_names = {skill.name for skill in assigned}
    if required_skill_names(names) <= assigned_names:
        return assigned
    # Fetch the bounded bundled playbook graph once, then close both kinds of
    # edge in memory. Cycles never become independent assignment roots.
    potential = required_skill_names(names | {skill for tool in candidates for skill in TOOL_REQUIRED_SKILLS[tool]})
    missing = potential - assigned_names
    companions: list[Skill] = []
    if missing:
        async with db.async_session_factory() as session:
            rows = await session.execute(
                sa_text(
                    "SELECT id, name, description, '' AS body, tags, required_tools, "
                    "enabled AS is_available_in_catalog, NULL AS is_registered_to_agent, "
                    "created_by_user_id, is_system_skill, created_at, updated_at, revision "
                    "FROM skills WHERE name = ANY(CAST(:names AS text[])) AND is_active = true AND enabled = true"
                ),
                {"names": sorted(missing)},
            )
            companions = [
                skill
                for skill in map(_row_to_skill, rows.all())
                if runtime_resource_is_enabled(
                    principal, resource_type="skill", resource_name=skill.name, resource_id=skill.id
                )
            ]
    catalog = {skill.name: skill for skill in [*assigned, *companions]}
    required = names
    while True:
        expanded = required_skill_names(required)
        for name in required & catalog.keys():
            for tool in catalog[name].required_tools & candidates:
                expanded.update(TOOL_REQUIRED_SKILLS[tool])
        if expanded == required:
            break
        required = expanded
    if unavailable := required - catalog.keys():
        raise ValueError(f"Required skills are missing or disabled: {', '.join(sorted(unavailable))}")
    resolved = [catalog[name] for name in sorted(required)]
    if scope is not None and any(skill.id not in scope for skill in resolved):
        raise ValueError("Run skill scope excludes required skill dependencies")
    return resolved
