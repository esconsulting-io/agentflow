"""
Skills API Endpoints.

Exposes the skill registry for listing and retrieving agent playbooks.
"""

from fastapi import APIRouter, Depends, HTTPException, Path, Query

from app.endpoints.shared import get_agent_by_id
from framework.middleware.auth0_middleware import get_current_user
from framework.skills import global_skill_registry

router = APIRouter(tags=["skills"])


def _skill_to_dict(skill, *, include_body: bool = False) -> dict:
    result = {
        "name": skill.name,
        "description": skill.description,
        "agents": skill.agents,
    }
    if include_body:
        result["body"] = skill.body
    return result


@router.get("/skills", summary="List All Skills", dependencies=[Depends(get_current_user)])
async def list_skills():
    """List all discovered skills with name, description, and agent assignments."""
    catalog = global_skill_registry.get_catalog()
    return [_skill_to_dict(s) for s in catalog]


@router.get("/skills/{skill_name}", summary="Get Skill Details", dependencies=[Depends(get_current_user)])
async def get_skill(skill_name: str = Path(..., description="Skill name")):
    """Get a skill by name, including its full playbook body."""
    skill = global_skill_registry.get_skill(skill_name)
    if not skill:
        raise HTTPException(status_code=404, detail=f"Skill '{skill_name}' not found")
    return _skill_to_dict(skill, include_body=True)


@router.get(
    "/skills/{skill_name}/content",
    summary="Get Skill Content",
    dependencies=[Depends(get_current_user)],
)
async def get_skill_content(
    skill_name: str = Path(..., description="Skill name"),
    file_path: str | None = Query(None, description="Relative path to a support file within the skill"),
):
    """Get the playbook markdown content for a skill, or a support file within it."""
    try:
        content = global_skill_registry.load_content(skill_name, file_path=file_path)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from None
    return {"name": skill_name, "file_path": file_path, "content": content}


@router.get(
    "/agent/{agent_id}/skills",
    summary="List Agent Skills",
    dependencies=[Depends(get_current_user)],
)
async def list_agent_skills(agent_id: str = Path(..., description="The agent ID")):
    """List skills assigned to a specific agent."""
    agent = await get_agent_by_id(agent_id)
    catalog = global_skill_registry.get_catalog(agent_name=agent.name)
    return [_skill_to_dict(s) for s in catalog]
