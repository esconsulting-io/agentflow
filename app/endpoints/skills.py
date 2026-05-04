"""
Skills API Endpoints.

Exposes the skills catalog (``skills`` + ``skill_files`` tables), tenant CRUD,
content fetch, and per-agent attach/detach via the ``agent_skills`` junction.
Layout parallels ``app/endpoints/artifact_types.py`` (admin guard, CRUD,
agent junction helpers).
"""

from __future__ import annotations

import re
import uuid as _uuid

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text as sa_text

from app.endpoints.principal_guards import require_tenant_admin_principal
from app.endpoints.shared import MessageResponse, get_agent_by_id
from app.middleware.auth0_middleware import Auth0User, get_current_user
from framework.database.connection import get_database
from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache
from framework.skills import Skill, get_skill, list_skills
from framework.skills.defaults import MAX_TAG_LENGTH, MAX_TAGS_PER_SKILL

router = APIRouter(tags=["skills"])


async def _require_skill_admin(current_user: Auth0User) -> None:
    await require_tenant_admin_principal(current_user, detail="Tenant admin scope required for skill changes.")


# Kebab-case, matching the Anthropic Claude Skills convention. Skill names
# are used as filenames (skills/<name>/SKILL.md) and in URL paths, never as
# XML tags or Python identifiers — so hyphens are fine. Tags share this
# pattern (see framework/skills/defaults._TAG_PATTERN).
_NAME_PATTERN = r"^[a-z0-9]+(-[a-z0-9]+)*$"

# The brand skill is rendered from brand_profile + tenant_config assets at
# bootstrap and on profile writes. Direct edits via /skills would be
# silently overwritten on the next render — block them and route admins
# to the brand-profile endpoints instead.
_MANAGED_SKILL_NAMES = frozenset({"brand"})


def _guard_managed_skill(skill: Skill) -> None:
    if skill.name in _MANAGED_SKILL_NAMES:
        raise HTTPException(
            status_code=409,
            detail=f"Skill '{skill.name}' is managed via /brand-profile. Edit the structured profile instead.",
        )


_TAG_PATTERN = re.compile(_NAME_PATTERN)


def _validate_tag_list(value: list[str] | None) -> list[str] | None:
    """Strip + dedupe tags and enforce the kebab-case shape used for skill names.

    Returning ``None`` for ``None`` input keeps PATCH-style "leave alone"
    semantics distinct from "set to empty list". Empty list is the explicit
    no-tags signal. The ``MAX_TAGS_PER_SKILL`` cap is checked against the
    cleaned (stripped + deduped) result so a payload with one duplicate of
    an otherwise-valid tag isn't rejected for being one over the limit.
    """
    if value is None:
        return None
    cleaned: list[str] = []
    for tag in value:
        if not isinstance(tag, str):
            raise ValueError("tags must be strings")
        stripped = tag.strip()
        if not stripped:
            continue
        if len(stripped) > MAX_TAG_LENGTH:
            raise ValueError(f"Tag '{stripped}' exceeds {MAX_TAG_LENGTH} chars")
        if not _TAG_PATTERN.match(stripped):
            raise ValueError(
                f"Tag '{stripped}' must be lowercase alphanumeric with single hyphens (matches {_NAME_PATTERN})"
            )
        if stripped not in cleaned:
            cleaned.append(stripped)
    if len(cleaned) > MAX_TAGS_PER_SKILL:
        raise ValueError(f"At most {MAX_TAGS_PER_SKILL} tags allowed (got {len(cleaned)})")
    return cleaned


class SkillCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=64, pattern=_NAME_PATTERN)
    description: str = Field(min_length=1, max_length=1024)
    body: str = ""
    tags: list[str] = Field(default_factory=list)
    files: dict[str, str] = Field(default_factory=dict)

    @field_validator("tags")
    @classmethod
    def _validate_tags(cls, value: list[str]) -> list[str]:
        cleaned = _validate_tag_list(value)
        return cleaned if cleaned is not None else []


class SkillUpdateRequest(BaseModel):
    description: str | None = Field(default=None, max_length=1024)
    body: str | None = None
    tags: list[str] | None = None
    files: dict[str, str] | None = None

    @field_validator("tags")
    @classmethod
    def _validate_tags(cls, value: list[str] | None) -> list[str] | None:
        return _validate_tag_list(value)


def _skill_to_dict(skill: Skill, *, agents: list[str], include_body: bool = False) -> dict:
    result = {
        "id": skill.id,
        "name": skill.name,
        "description": skill.description,
        "tags": list(skill.tags),
        "agents": agents,
    }
    if include_body:
        result["body"] = skill.body
    return result


async def _agents_by_skill(db, skill_ids: list[str]) -> dict[str, list[str]]:
    """``{skill_id: [agent_name, ...]}`` from ``agent_skills`` joined to ``agents``.

    Every input id is keyed in the result (empty list when no active bindings)
    so callers can index without checks. Mirrors
    ``app/endpoints/knowledge_bases/list_get._get_agents_by_kb``.
    """
    mapping: dict[str, list[str]] = {sid: [] for sid in skill_ids}
    if not skill_ids:
        return mapping
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa_text(
                "SELECT s.skill_id::text, a.name "
                "FROM agent_skills s JOIN agents a ON a.id = s.agent_id "
                "WHERE s.is_active = true AND a.is_active = true "
                "AND s.skill_id = ANY(:skill_ids) "
                "ORDER BY s.skill_id, a.name"
            ),
            {"skill_ids": [_uuid.UUID(sid) for sid in skill_ids]},
        )
        for skill_id, agent_name in result.all():
            mapping[skill_id].append(agent_name)
    return mapping


async def _skill_detail_dict(db, skill: Skill) -> dict:
    """Detail payload: skill metadata, full body, the support-file listing
    (path + byte size, sorted, excludes SKILL.md), and the agent names this
    skill is bound to via ``agent_skills``. Empty lists for single-file or
    unbound skills."""
    agents_map = await _agents_by_skill(db, [skill.id])
    result = _skill_to_dict(skill, agents=agents_map[skill.id], include_body=True)
    result["files"] = await skill.list_file_entries(db)
    return result


@router.get("/skills", summary="List All Skills", dependencies=[Depends(get_current_user)])
async def get_skills():
    db = await get_database()
    skills = await list_skills(db=db)
    agents_map = await _agents_by_skill(db, [s.id for s in skills])
    return [_skill_to_dict(s, agents=agents_map[s.id]) for s in skills]


@router.get("/skills/{id_or_name}", summary="Get Skill Details", dependencies=[Depends(get_current_user)])
async def get_skill_details(id_or_name: str = Path(..., description="Skill id or name")):
    db = await get_database()
    skill = await get_skill(db, id_or_name)
    if skill is None:
        raise HTTPException(status_code=404, detail=f"Skill '{id_or_name}' not found")
    return await _skill_detail_dict(db, skill)


@router.get(
    "/skills/{id_or_name}/content",
    summary="Get Skill Content",
    dependencies=[Depends(get_current_user)],
)
async def get_skill_content(
    id_or_name: str = Path(..., description="Skill id or name"),
    file_path: str | None = Query(None, description="Relative path to a support file within the skill"),
):
    db = await get_database()
    skill = await get_skill(db, id_or_name)
    if skill is None:
        raise HTTPException(status_code=404, detail=f"Skill '{id_or_name}' not found")
    try:
        content = await skill.load_content(db, file_path=file_path)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from None
    return {"id": skill.id, "name": skill.name, "file_path": file_path, "content": content}


@router.post("/skills", summary="Create Skill")
async def create_skill(request: SkillCreateRequest, current_user: Auth0User = Depends(get_current_user)):
    await _require_skill_admin(current_user)
    db = await get_database()
    if request.name in _MANAGED_SKILL_NAMES:
        # Block POST'ing a managed name even if the bootstrapped row was deleted
        # directly from the database. Otherwise an admin could create a
        # user-owned 'brand' row with a random UUID, and the next call to
        # ``render_and_persist_brand_skill`` would collide on its deterministic
        # UUID and fail.
        raise HTTPException(
            status_code=409,
            detail=f"Skill '{request.name}' is managed via /brand-profile. Edit the structured profile instead.",
        )
    if await get_skill(db, request.name) is not None:
        raise HTTPException(status_code=409, detail=f"Skill '{request.name}' already exists.")
    row = await db.create_db_skill(
        name=request.name,
        description=request.description,
        body=request.body,
        tags=request.tags,
        files=request.files,
        created_by_user_id=current_user.auth0_user_id,
    )
    skill = await get_skill(db, row["id"])
    if skill is None:
        raise HTTPException(status_code=500, detail="Created row not found")
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    return await _skill_detail_dict(db, skill)


@router.put("/skills/{id_or_name}", summary="Update Skill")
async def update_skill(
    request: SkillUpdateRequest,
    id_or_name: str = Path(..., description="Skill id or name"),
    current_user: Auth0User = Depends(get_current_user),
):
    await _require_skill_admin(current_user)
    db = await get_database()
    skill = await get_skill(db, id_or_name)
    if skill is None:
        raise HTTPException(status_code=404, detail=f"Skill '{id_or_name}' not found.")
    _guard_managed_skill(skill)
    await db.update_db_skill(
        skill.id,
        description=request.description,
        body=request.body,
        tags=request.tags,
        files=request.files,
    )
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    fresh = await get_skill(db, skill.id)
    return await _skill_detail_dict(db, fresh or skill)


@router.delete("/skills/{id_or_name}", summary="Delete Skill", response_model=MessageResponse)
async def delete_skill(
    id_or_name: str = Path(..., description="Skill id or name"),
    current_user: Auth0User = Depends(get_current_user),
):
    await _require_skill_admin(current_user)
    db = await get_database()
    skill = await get_skill(db, id_or_name)
    if skill is None:
        raise HTTPException(status_code=404, detail=f"Skill '{id_or_name}' not found.")
    _guard_managed_skill(skill)
    await db.delete_db_skill(skill.id)
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    return MessageResponse(message=f"Skill '{skill.name}' deleted.")


@router.get(
    "/agents/{id}/skills",
    summary="List Agent Skills",
    dependencies=[Depends(get_current_user)],
)
async def get_agent_skills(id: str = Path(..., description="The agent ID")):
    agent = await get_agent_by_id(id)
    skills = await agent.list_skills()
    db = await get_database()
    agents_map = await _agents_by_skill(db, [s.id for s in skills])
    return [_skill_to_dict(s, agents=agents_map[s.id]) for s in skills]


@router.post(
    "/agents/{id}/skills/{skill_id}",
    summary="Attach Skill to Agent",
    response_model=MessageResponse,
)
async def attach_skill_to_agent(
    id: str = Path(..., description="The agent ID"),
    skill_id: str = Path(..., description="Skill ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    await _require_skill_admin(current_user)
    await get_agent_by_id(id)
    db = await get_database()
    if await get_skill(db, skill_id) is None:
        raise HTTPException(status_code=404, detail=f"Skill '{skill_id}' not found")
    await db.assign_skill(id, skill_id)
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    return MessageResponse(message=f"Skill '{skill_id}' attached to agent '{id}'")


@router.delete(
    "/agents/{id}/skills/{skill_id}",
    summary="Detach Skill from Agent",
    response_model=MessageResponse,
)
async def detach_skill_from_agent(
    id: str = Path(..., description="The agent ID"),
    skill_id: str = Path(..., description="Skill ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    await _require_skill_admin(current_user)
    await get_agent_by_id(id)
    db = await get_database()
    removed = await db.unassign_skill(id, skill_id)
    if not removed:
        raise HTTPException(
            status_code=404,
            detail=f"Skill '{skill_id}' not assigned to agent '{id}'",
        )
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    return MessageResponse(message=f"Skill '{skill_id}' detached from agent '{id}'")
