"""
Agent manifest endpoint — what content is registered for this agent?

Returns the prompt blocks, artifact types, skills, tools, sub-agents, and
knowledge bases assigned to a given agent. Single-query introspection.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Path

from app.endpoints.shared import get_agent_registry
from framework.artifacts import list_artifacts
from framework.database.connection import get_database
from framework.middleware.auth0_middleware import get_current_principal
from framework.prompts.block_registry import prompt_block_registry
from framework.skills import list_skills

router = APIRouter(tags=["manifests"])


@router.get("/agents/{name}/manifest", dependencies=[Depends(get_current_principal)])
async def get_agent_manifest(name: str = Path(..., description="Agent name, e.g. MainAgent")) -> dict:
    """Return the content catalog assigned to ``name`` via the junction tables."""
    agent_id = await _resolve_agent_id(name)
    db = await get_database()
    return {
        "agent": name,
        "prompts": prompts(name),
        "artifacts": await artifacts(db, agent_id),
        "skills": await skills(db, agent_id),
    }


async def _resolve_agent_id(name: str) -> str:
    registry = get_agent_registry()
    agent = await registry.get_agent_by_name(name)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent '{name}' not found")
    agent_id = getattr(agent, "_db_agent_id", None)
    if not agent_id:
        raise HTTPException(status_code=404, detail=f"Agent '{name}' not found")
    return agent_id


def prompts(agent_name: str) -> dict[str, list[dict]]:
    """Split prompt blocks into static + dynamic buckets, preserving render order."""
    regs = prompt_block_registry.list(
        agent_name,
        tier="agent",
        renderable_only=True,
    )
    regs.sort(key=lambda r: r.order if r.order is not None else 10_000)
    static = [
        {
            "name": r.name,
            "category": r.category,
            "order": r.order,
            "description": r.description,
        }
        for r in regs
        if r.content is not None
    ]

    session_regs = prompt_block_registry.list(
        agent_name,
        tier="session",
        renderable_only=True,
    )
    dynamic = [
        {
            "name": r.name,
            "category": r.category,
            "ttl": r.ttl,
            "description": r.description,
        }
        for r in session_regs
        if r.builder is not None
    ]
    return {"static": static, "dynamic": dynamic}


async def artifacts(db, agent_id: str) -> list[dict]:
    return [
        {
            "id": spec.id,
            "name": spec.name,
            "label": spec.label,
            "icon": spec.icon,
            "actions": list(spec.actions.keys()),
            "display_mode": spec.display_mode,
        }
        for spec in await list_artifacts(db=db, agent_id=agent_id)
    ]


async def skills(db, agent_id: str) -> list[dict]:
    return [
        {"id": skill.id, "name": skill.name, "description": skill.description}
        for skill in await list_skills(db=db, agent_id=agent_id)
    ]
