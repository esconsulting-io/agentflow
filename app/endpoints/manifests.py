"""
Agent manifest endpoint — what content is registered for this agent?

Returns the complete view of prompt blocks, artifact types, skills, tools,
sub-agents, and knowledge bases targeted at a given agent. Single-query
introspection for the content system.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Path

from framework.artifacts.artifact import ARTIFACTS
from framework.middleware.auth0_middleware import get_current_principal
from framework.prompts.block_registry import global_prompt_block_registry
from framework.skills import global_skill_registry

router = APIRouter(tags=["manifests"])


@router.get("/agents/{name}/manifest", dependencies=[Depends(get_current_principal)])
async def get_agent_manifest(name: str = Path(..., description="Agent name, e.g. MainAgent")) -> dict:
    """Return the content catalog targeted at ``name``.

    Targeting follows the ``agent=[...]`` declarations on each block/artifact
    and the ``agents: […]`` frontmatter on each skill. Empty targeting means
    "all agents" — those entries are included for every caller.
    """
    return {
        "agent": name,
        "prompts": prompts_for(name),
        "artifacts": artifacts_for(name),
        "skills": skills_for(name),
    }


def prompts_for(agent_name: str) -> dict[str, list[dict]]:
    """Split prompt blocks into static + dynamic buckets, preserving render order."""
    regs = global_prompt_block_registry.get_blocks_for_agent(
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

    # Session-tier blocks (dynamic, async-fetched) — also filtered by agent.
    session_regs = global_prompt_block_registry.get_blocks_for_agent(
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


def artifacts_for(agent_name: str) -> list[dict]:
    """Return artifact types whose teaching prompt targets this agent."""
    return [
        {
            "type": spec.type_name,
            "label": spec.label,
            "icon": spec.icon,
            "actions": list(spec.actions.keys()),
            "display_mode": spec.display_mode,
        }
        for spec in ARTIFACTS.values()
        if not spec.agents or agent_name in spec.agents
    ]


def skills_for(agent_name: str) -> list[dict]:
    """Return discoverable skills available to this agent."""
    return [
        {
            "name": skill.name,
            "description": skill.description,
        }
        for skill in global_skill_registry.get_catalog(agent_name=agent_name)
    ]
