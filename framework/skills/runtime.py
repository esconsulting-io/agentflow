"""Run-specific playbook composition without persistent skill grants."""

from sqlalchemy import text as sa_text

from framework.context.tool_context import get_auth_principal
from framework.execution.scoped_runtime import runtime_resource_is_enabled
from framework.skills.catalog import GOAL_SKILL_NAME, required_skill_names
from framework.skills.skill import Skill, _row_to_skill, list_skills


async def list_runtime_skills(
    *, db, agent_id: str, scope: list[str] | None = None, goal_mode_active: bool = False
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
    if goal_mode_active:
        names.add(GOAL_SKILL_NAME)
    required = required_skill_names(names)
    missing = required - {skill.name for skill in assigned}
    if not missing:
        return assigned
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
    if unavailable := missing - {skill.name for skill in companions}:
        raise ValueError(f"Required skills are missing or disabled: {', '.join(sorted(unavailable))}")
    if scope is not None and any(skill.id not in scope for skill in companions):
        raise ValueError("Run skill scope excludes required skill dependencies")
    return sorted([*assigned, *companions], key=lambda skill: skill.name)
