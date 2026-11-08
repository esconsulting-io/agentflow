"""
Skills API Endpoints.

Exposes the skills catalog (``skills`` + ``skill_files`` tables), tenant CRUD,
content fetch, and per-agent attach/detach via the ``agent_skills`` junction.
Layout parallels ``app/endpoints/artifact_types.py`` (admin guard, CRUD,
agent junction helpers).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictStr, model_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.endpoints.catalog_scope import (
    cached_catalog_scope_selection,
    catalog_write_error_boundary,
    get_catalog_principal,
)
from app.endpoints.control_plane_permissions import has_skill_scope_for_machine, require_skill_scope_for_machine
from app.endpoints.principal_guards import (
    is_tenant_admin_principal,
    require_tenant_admin_principal,
)
from app.endpoints.scope_selection import resolve_admin_scope_selection
from app.endpoints.shared import (
    MessageResponse,
    ResourceAvailabilityUpdate,
    _resolve_agent_db_id,
    attach_agent_resource_with_required_tools,
    detach_agent_resource,
    get_agent_by_id,
    invalidate_tenant_runtime_caches,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from app.scope_headers import selected_scope_headers_present
from framework.agents.access import can_access_admin_agents
from framework.database._sqlstate import PG_UNIQUE_VIOLATION, sqlstate
from framework.database.connection import get_database
from framework.database.postgresql import PostgreSQLDatabase
from framework.plugins.contracts import ScopeRef
from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache
from framework.services.admin_audit_log_service import record_audit_event
from framework.services.agent_catalog_service import agent_metadata_read_session, get_active_agent_catalog_entry
from framework.services.brand_profile_service import BRAND_SKILL_NAME
from framework.services.catalog_agent_associations import visible_agent_associations
from framework.services.catalog_scope_policy import can_manage_catalog_owner
from framework.skills import (
    Skill,
    SkillFileEntry,
    SkillFileNotFoundError,
    default_skill_ids_for_new_agents,
    get_skill,
    list_skill_file_entries,
    list_skills,
)
from framework.skills.draft import SkillDraftContent, parse_skill_import
from framework.skills.validation import (
    MAX_SKILL_BODY_LENGTH,
    SkillDeleteFilePaths,
    SkillDescription,
    SkillFiles,
    SkillFrontmatter,
    SkillRequiredTools,
    SkillTags,
    SkillUploadPath,
)

router = APIRouter(
    tags=["skills"], dependencies=[Depends(catalog_write_error_boundary), Depends(get_catalog_principal)]
)

_SKILL_ADMIN_DETAIL = "Tenant admin permission required for skill changes."

CurrentUser = Annotated[AuthenticatedPrincipal, Depends(get_current_user)]
SkillIdOrName = Annotated[str, Path(description="Skill id or name")]
AgentIdPath = Annotated[str, Path(alias="id", description="The agent ID")]
SkillIdPath = Annotated[str, Path(description="Skill ID")]
IncludeDisabledSkill = Annotated[bool, Query(description="Allow reading a globally disabled skill")]


class SkillUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: SkillDescription | None = None
    body: str | None = Field(default=None, max_length=MAX_SKILL_BODY_LENGTH)
    tags: SkillTags | None = None
    required_tools: SkillRequiredTools | None = None
    files: SkillFiles | None = None
    delete_files: SkillDeleteFilePaths | None = None
    expected_revision: int | None = Field(default=None, ge=1)
    frontmatter: SkillFrontmatter | None = None

    @model_validator(mode="after")
    def _validate_file_patch_conflicts(self) -> SkillUpdateRequest:
        has_scalar_change = (
            self.description is not None
            or self.body is not None
            or self.tags is not None
            or self.required_tools is not None
            or self.frontmatter is not None
        )
        has_file_change = bool(self.files) or bool(self.delete_files)
        if not has_scalar_change and not has_file_change:
            raise ValueError("At least one skill field change must be provided")
        if self.files and self.delete_files:
            overlap = sorted(set(self.files) & set(self.delete_files))
            if overlap:
                raise ValueError(f"Cannot upsert and delete the same skill support file(s): {overlap}")
        return self


class SkillImportPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    files: dict[SkillUploadPath, StrictStr] = Field(min_length=1)


class SkillFileEntryResponse(BaseModel):
    path: str
    size: int


class _SkillFields(BaseModel):
    """Fields every skill response carries, in wire order."""

    id: str
    name: str
    description: str
    tags: list[str]
    required_tools: list[str]
    required_skills: list[str]
    required_artifacts: list[str]
    available: bool
    available_in_catalog: bool
    registered_to_agent: bool | None
    origin: Literal["custom", "system"]
    editable: bool
    managed: bool
    created_by_user_id: str | None
    created_at: datetime | None
    updated_at: datetime | None
    revision: int
    owner_scope: ScopeRef | None
    agents: list[str]
    default_for_new_agent: bool


class SkillResponse(_SkillFields):
    """A catalog row; ``files`` is present only when the route includes support-file metadata."""

    files: list[SkillFileEntryResponse] | None = None


class SkillDetailResponse(_SkillFields):
    """A skill with its body, frontmatter, and support-file listing."""

    body: str
    frontmatter: dict[str, JsonValue]
    files: list[SkillFileEntryResponse]


class SkillContentResponse(BaseModel):
    id: str
    name: str
    file_path: str | None
    content: str


async def _require_skill_admin(current_user: AuthenticatedPrincipal) -> None:
    if not can_access_admin_agents(current_user):
        raise HTTPException(status_code=403, detail=_SKILL_ADMIN_DETAIL)
    await require_tenant_admin_principal(current_user, detail=_SKILL_ADMIN_DETAIL)


async def _require_skill_write(current_user: AuthenticatedPrincipal) -> None:
    """Tenant-admin write gate for skill definitions, catalog availability, and agent skill junction ops."""
    await _require_skill_admin(current_user)
    require_skill_scope_for_machine(current_user, "skills:write")


async def require_skill(
    db: PostgreSQLDatabase,
    id_or_name: str,
    *,
    include_disabled: bool,
    include_body: bool = True,
    session: AsyncSession | None = None,
) -> Skill:
    """Load a readable skill by id or name, or raise 404."""
    skill = await get_skill(
        db, id_or_name, include_disabled=include_disabled, include_body=include_body, session=session
    )
    if skill is None:
        raise HTTPException(status_code=404, detail=f"Skill '{id_or_name}' not found")
    return skill


def _is_managed_skill(skill: Skill) -> bool:
    """The brand skill is rendered from the brand profile; direct /skills edits would be overwritten."""
    return skill.name == BRAND_SKILL_NAME


def _is_custom_skill(skill: Skill) -> bool:
    return bool(skill.created_by_user_id)


def _guard_editable_skill(skill: Skill) -> None:
    if _is_managed_skill(skill):
        raise HTTPException(
            status_code=409,
            detail=f"Skill '{skill.name}' is managed via /brand-profile. Edit the structured profile instead.",
        )
    if not _is_custom_skill(skill):
        raise HTTPException(
            status_code=409,
            detail=f"Skill '{skill.name}' is system-managed and cannot be edited from settings.",
        )
    if not can_manage_catalog_owner(skill.owner_scope):
        raise HTTPException(status_code=403, detail="Skill definition can only be edited at its creation scope.")


async def _can_edit_custom_skills(current_user: AuthenticatedPrincipal, skills: Sequence[Skill]) -> bool:
    """Whether the caller is a tenant admin, asked only when some listed skill is an editable custom skill."""
    return any(_is_custom_skill(skill) and not _is_managed_skill(skill) for skill in skills) and (
        await is_tenant_admin_principal(current_user, detail=_SKILL_ADMIN_DETAIL)
    )


def _can_edit_skill(skill: Skill, *, current_user: AuthenticatedPrincipal, can_edit_custom_skills: bool) -> bool:
    return (
        can_edit_custom_skills
        and _is_custom_skill(skill)
        and not _is_managed_skill(skill)
        and has_skill_scope_for_machine(current_user, "skills:write")
        and can_access_admin_agents(current_user)
        and can_manage_catalog_owner(skill.owner_scope)
    )


def _skill_fields(
    skill: Skill,
    *,
    agents: list[str],
    current_user: AuthenticatedPrincipal,
    can_edit_custom_skills: bool,
    default_skill_ids: frozenset[str],
) -> _SkillFields:
    return _SkillFields(
        id=skill.id,
        name=skill.name,
        description=skill.description,
        tags=list(skill.tags),
        required_tools=sorted(skill.required_tools),
        required_skills=sorted(skill.required_skills),
        required_artifacts=sorted(skill.required_artifacts),
        available=skill.is_available,
        available_in_catalog=skill.is_available_in_catalog,
        registered_to_agent=skill.is_registered_to_agent,
        origin="custom" if _is_custom_skill(skill) else "system",
        editable=_can_edit_skill(skill, current_user=current_user, can_edit_custom_skills=can_edit_custom_skills),
        managed=_is_managed_skill(skill),
        created_by_user_id=skill.created_by_user_id,
        created_at=skill.created_at,
        updated_at=skill.updated_at,
        revision=skill.revision,
        owner_scope=skill.owner_scope,
        agents=agents,
        default_for_new_agent=skill.id in default_skill_ids,
    )


def _file_entry_responses(entries: list[SkillFileEntry]) -> list[SkillFileEntryResponse]:
    return [SkillFileEntryResponse(path=entry.path, size=entry.size) for entry in entries]


async def _skill_list_responses(
    skills: list[Skill],
    *,
    agents_by_skill: dict[str, list[str]],
    file_entries_by_skill: dict[str, list[SkillFileEntry]] | None,
    current_user: AuthenticatedPrincipal,
) -> list[SkillResponse]:
    """Build catalog rows from already-loaded associations; ``files`` is set only when entries were loaded."""
    can_edit_custom_skills = await _can_edit_custom_skills(current_user, skills)
    default_skill_ids = frozenset(default_skill_ids_for_new_agents())
    responses: list[SkillResponse] = []
    for skill in skills:
        fields = _skill_fields(
            skill,
            agents=agents_by_skill.get(skill.id, []),
            current_user=current_user,
            can_edit_custom_skills=can_edit_custom_skills,
            default_skill_ids=default_skill_ids,
        )
        if file_entries_by_skill is None:
            responses.append(SkillResponse(**dict(fields)))
        else:
            responses.append(
                SkillResponse(**dict(fields), files=_file_entry_responses(file_entries_by_skill[skill.id]))
            )
    return responses


def _skill_detail_response(
    skill: Skill,
    *,
    agents: list[str],
    file_entries: list[SkillFileEntry],
    current_user: AuthenticatedPrincipal,
    can_edit_custom_skills: bool,
) -> SkillDetailResponse:
    """Detail payload: skill metadata, full body, the support-file listing
    (path + byte size, sorted, excludes SKILL.md), and the agent names this
    skill is bound to via ``agent_skills``. Empty lists for single-file or
    unbound skills."""
    return SkillDetailResponse(
        **dict(
            _skill_fields(
                skill,
                agents=agents,
                current_user=current_user,
                can_edit_custom_skills=can_edit_custom_skills,
                default_skill_ids=frozenset(default_skill_ids_for_new_agents()),
            )
        ),
        body=skill.require_body(),
        frontmatter=skill.require_frontmatter(),
        files=_file_entry_responses(file_entries),
    )


async def _load_skill_detail(
    db: PostgreSQLDatabase, skill: Skill, *, current_user: AuthenticatedPrincipal
) -> SkillDetailResponse:
    """Detail payload for a caller that passed the skill write gate, so custom-skill edit rights are theirs."""
    agents_by_skill = visible_agent_associations(await db.get_agent_names_by_skill([skill.id]), principal=current_user)
    return _skill_detail_response(
        skill,
        agents=agents_by_skill.get(skill.id, []),
        file_entries=await skill.list_file_entries(db),
        current_user=current_user,
        can_edit_custom_skills=True,
    )


@router.get(
    "/skills",
    summary="List All Skills",
    response_model=list[SkillResponse],
    response_model_exclude_unset=True,
)
async def get_skills(
    current_user: CurrentUser,
    include_files: Annotated[bool, Query(description="Include support-file metadata for each skill")] = False,
    include_disabled: Annotated[bool, Query(description="Include globally disabled skills")] = False,
) -> list[SkillResponse]:
    if include_disabled:
        await _require_skill_admin(current_user)
    db = await get_database()
    async with db.async_session_factory() as session:
        skills = await list_skills(db=db, include_disabled=include_disabled, session=session)
        skill_ids = [skill.id for skill in skills]
        agents_by_skill = visible_agent_associations(
            await db.get_agent_names_by_skill(skill_ids, session=session), principal=current_user
        )
        file_entries_by_skill = await list_skill_file_entries(db, skill_ids, session=session) if include_files else None
    return await _skill_list_responses(
        skills,
        agents_by_skill=agents_by_skill,
        file_entries_by_skill=file_entries_by_skill,
        current_user=current_user,
    )


@router.post(
    "/skills/import-preview",
    summary="Parse Skill Upload",
    response_model=SkillDraftContent,
)
async def preview_skill_import(
    request: SkillImportPreviewRequest,
    current_user: CurrentUser,
) -> SkillDraftContent:
    """Parse one uploaded skill directory or Markdown file without persisting it."""
    await _require_skill_write(current_user)
    try:
        return parse_skill_import(request.files)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/skills/{id_or_name}", summary="Get Skill Details", response_model=SkillDetailResponse)
async def get_skill_details(
    id_or_name: SkillIdOrName,
    current_user: CurrentUser,
    include_disabled: IncludeDisabledSkill = False,
) -> SkillDetailResponse:
    if include_disabled:
        await _require_skill_admin(current_user)
    db = await get_database()
    async with db.async_session_factory() as session:
        skill = await require_skill(db, id_or_name, include_disabled=include_disabled, session=session)
        agents_by_skill = visible_agent_associations(
            await db.get_agent_names_by_skill([skill.id], session=session), principal=current_user
        )
        file_entries = await skill.list_file_entries(db, session=session)
    return _skill_detail_response(
        skill,
        agents=agents_by_skill.get(skill.id, []),
        file_entries=file_entries,
        current_user=current_user,
        can_edit_custom_skills=await _can_edit_custom_skills(current_user, [skill]),
    )


@router.get("/skills/{id_or_name}/content", summary="Get Skill Content", response_model=SkillContentResponse)
async def get_skill_content(
    id_or_name: SkillIdOrName,
    current_user: CurrentUser,
    file_path: Annotated[str | None, Query(description="Relative path to a support file within the skill")] = None,
    include_disabled: IncludeDisabledSkill = False,
) -> SkillContentResponse:
    if include_disabled:
        await _require_skill_admin(current_user)
    db = await get_database()
    async with db.async_session_factory() as session:
        skill = await require_skill(
            db, id_or_name, include_disabled=include_disabled, include_body=not file_path, session=session
        )
        try:
            content = await skill.load_content(db, file_path=file_path, session=session)
        except SkillFileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
    return SkillContentResponse(id=skill.id, name=skill.name, file_path=file_path, content=content)


@router.post("/skills", summary="Create Skill", response_model=SkillDetailResponse)
async def create_skill(
    request: SkillDraftContent,
    current_user: CurrentUser,
    http_request: Request,
) -> SkillDetailResponse:
    await _require_skill_write(current_user)
    selection = cached_catalog_scope_selection(http_request, current_user)
    if selection is None and selected_scope_headers_present(http_request):
        selection = await resolve_admin_scope_selection(http_request, current_user, scope_label="Skill creation")
    # A directory root is the tenant catalog, not a private child-scope definition.
    creation_scope_path = (
        tuple(segment.ref for segment in selection[1].segments)
        if selection is not None and len(selection[1].segments) > 1
        else ()
    )
    db = await get_database()
    if request.name == BRAND_SKILL_NAME:
        # Block POST'ing a managed name even if the bootstrapped row was deleted
        # directly from the database. Otherwise an admin could create a
        # user-owned 'brand' row with a random UUID, and the next call to
        # ``render_and_persist_brand_skill`` would collide on its deterministic
        # UUID and fail.
        raise HTTPException(
            status_code=409,
            detail=f"Skill '{request.name}' is managed via /brand-profile. Edit the structured profile instead.",
        )
    if await get_skill(db, request.name, include_disabled=True) is not None:
        raise HTTPException(status_code=409, detail=f"Skill '{request.name}' already exists.")
    try:
        row = await db.create_db_skill(
            name=request.name,
            description=request.description,
            body=request.body,
            tags=request.tags,
            required_tools=request.required_tools,
            required_artifacts=request.required_artifacts,
            required_skills=request.required_skills,
            frontmatter=request.frontmatter,
            files=request.files,
            created_by_user_id=current_user.user_id,
            creation_scope_path=creation_scope_path,
        )
    except IntegrityError as exc:
        if sqlstate(exc) != PG_UNIQUE_VIOLATION:
            raise
        raise HTTPException(status_code=409, detail=f"Skill '{request.name}' already exists.") from exc
    skill = await get_skill(db, row["id"], include_disabled=True)
    if skill is None:
        raise HTTPException(status_code=500, detail="Created row not found")
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    response = await _load_skill_detail(db, skill, current_user=current_user)
    await record_audit_event(
        tenant_name=current_user.tenant_name,
        actor_user_id=current_user.user_id,
        actor_principal_type=current_user.principal_type,
        action="skill.create",
        resource_type="skill",
        resource_id=skill.id,
        before=None,
        after=response.model_dump(),
    )
    return response


@router.put("/skills/{id_or_name}", summary="Update Skill", response_model=SkillDetailResponse)
async def update_skill(
    request: SkillUpdateRequest,
    id_or_name: SkillIdOrName,
    current_user: CurrentUser,
) -> SkillDetailResponse:
    """Atomically update a skill, its files, and every consumer's required tools."""
    await _require_skill_write(current_user)
    db = await get_database()
    skill = await require_skill(db, id_or_name, include_disabled=True)
    _guard_editable_skill(skill)
    if request.expected_revision is not None and skill.revision != request.expected_revision:
        raise HTTPException(
            status_code=409,
            detail={"message": "Skill revision conflict", "current_revision": skill.revision},
        )
    before = await _load_skill_detail(db, skill, current_user=current_user)
    updated = await db.update_db_skill(
        skill.id,
        description=request.description,
        body=request.body,
        tags=request.tags,
        required_tools=request.required_tools,
        frontmatter=request.frontmatter,
        upsert_files=request.files,
        delete_file_paths=request.delete_files,
        expected_revision=request.expected_revision,
    )
    fresh = await get_skill(db, skill.id, include_disabled=True)
    if updated is None:
        if fresh is None:
            raise HTTPException(status_code=404, detail=f"Skill '{id_or_name}' not found")
        if request.expected_revision is not None:
            raise HTTPException(
                status_code=409,
                detail={"message": "Skill revision conflict", "current_revision": fresh.revision},
            )
        raise HTTPException(status_code=500, detail="Skill update failed")
    if fresh is None:
        raise HTTPException(status_code=500, detail="Updated row not found")
    if request.required_tools is not None:
        await invalidate_tenant_runtime_caches(tools=True, operation="skill requirement update")
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    response = await _load_skill_detail(db, fresh, current_user=current_user)
    await record_audit_event(
        tenant_name=current_user.tenant_name,
        actor_user_id=current_user.user_id,
        actor_principal_type=current_user.principal_type,
        action="skill.update",
        resource_type="skill",
        resource_id=skill.id,
        before=before.model_dump(),
        after=response.model_dump(),
    )
    return response


@router.delete("/skills/{id_or_name}", summary="Delete Skill", response_model=MessageResponse)
async def delete_skill(
    id_or_name: SkillIdOrName,
    current_user: CurrentUser,
) -> MessageResponse:
    await _require_skill_write(current_user)
    db = await get_database()
    skill = await require_skill(db, id_or_name, include_disabled=True)
    _guard_editable_skill(skill)
    before = await _load_skill_detail(db, skill, current_user=current_user)
    await db.delete_db_skill(skill.id)
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    await invalidate_tenant_runtime_caches(tools=True, operation="skill deletion")
    await record_audit_event(
        tenant_name=current_user.tenant_name,
        actor_user_id=current_user.user_id,
        actor_principal_type=current_user.principal_type,
        action="skill.delete",
        resource_type="skill",
        resource_id=skill.id,
        before=before.model_dump(),
        after=None,
    )
    return MessageResponse(message=f"Skill '{skill.name}' deleted.")


@router.patch("/skills/{id_or_name}/enabled", summary="Set Skill Availability", response_model=SkillDetailResponse)
async def update_skill_availability(
    request: ResourceAvailabilityUpdate,
    id_or_name: SkillIdOrName,
    current_user: CurrentUser,
) -> SkillDetailResponse:
    await _require_skill_write(current_user)
    db = await get_database()
    skill = await require_skill(db, id_or_name, include_disabled=True)
    before = await _load_skill_detail(db, skill, current_user=current_user)
    row = await db.set_db_skill_available(skill.id, request.enabled)
    if not row:
        raise HTTPException(status_code=404, detail=f"Skill '{id_or_name}' not found")
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    await invalidate_tenant_runtime_caches(tools=True, operation="skill availability update")
    fresh = await get_skill(db, skill.id, include_disabled=True)
    if fresh is None:
        raise HTTPException(status_code=500, detail="Updated row not found")
    response = await _load_skill_detail(db, fresh, current_user=current_user)
    await record_audit_event(
        tenant_name=current_user.tenant_name,
        actor_user_id=current_user.user_id,
        actor_principal_type=current_user.principal_type,
        action="skill.availability.update",
        resource_type="skill",
        resource_id=skill.id,
        before=before.model_dump(),
        after=response.model_dump(),
    )
    return response


@router.get("/agents/{id}/skills", summary="List Agent Skills", response_model=list[SkillResponse])
async def get_agent_skills(
    agent_id: AgentIdPath,
    current_user: CurrentUser,
    include_disabled: Annotated[bool, Query(description="Include disabled agent-skill assignments")] = False,
    include_unavailable: Annotated[
        bool, Query(description="Include globally paused skills still registered to this agent")
    ] = False,
) -> list[SkillResponse]:
    if include_disabled or include_unavailable:
        await _require_skill_admin(current_user)
    db = await get_database()
    async with agent_metadata_read_session(db, agent_id=agent_id) as session:
        agent = await get_active_agent_catalog_entry(agent_id, session=session)
        skills = await list_skills(
            db=db,
            agent_id=_resolve_agent_db_id(agent, agent_id),
            include_disabled=include_disabled,
            include_unavailable=include_unavailable,
            session=session,
        )
        skill_ids = [skill.id for skill in skills]
        agents_by_skill = visible_agent_associations(
            await db.get_agent_names_by_skill(skill_ids, session=session), principal=current_user
        )
        file_entries_by_skill = await list_skill_file_entries(db, skill_ids, session=session)
    return await _skill_list_responses(
        skills,
        agents_by_skill=agents_by_skill,
        file_entries_by_skill=file_entries_by_skill,
        current_user=current_user,
    )


@router.post(
    "/agents/{id}/skills/{skill_id}",
    summary="Attach Skill to Agent",
    response_model=MessageResponse,
)
async def attach_skill_to_agent(
    agent_id: AgentIdPath,
    skill_id: SkillIdPath,
    current_user: CurrentUser,
) -> MessageResponse:
    await _require_skill_write(current_user)
    agent = await get_agent_by_id(agent_id)
    db = await get_database()
    skill = await require_skill(db, skill_id, include_disabled=True)
    if not skill.is_available_in_catalog:
        raise HTTPException(
            status_code=409,
            detail=f"Skill '{skill.name}' is unavailable in the catalog and cannot be registered to an agent",
        )
    await attach_agent_resource_with_required_tools(
        db,
        _resolve_agent_db_id(agent, agent_id),
        resource_type="skill",
        resource_id=skill.id,
        operation="skill attachment",
    )
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    return MessageResponse(message=f"Skill '{skill_id}' attached to agent '{agent_id}'")


@router.patch(
    "/agents/{id}/skills/{skill_id}/enabled",
    summary="Set Agent Skill Registration",
    response_model=SkillResponse,
)
async def update_agent_skill_registration(
    request: ResourceAvailabilityUpdate,
    agent_id: AgentIdPath,
    skill_id: SkillIdPath,
    current_user: CurrentUser,
) -> SkillResponse:
    await _require_skill_write(current_user)
    agent = await get_agent_by_id(agent_id)
    db = await get_database()
    skill = await require_skill(db, skill_id, include_disabled=True)
    if request.enabled and not skill.is_available_in_catalog:
        raise HTTPException(
            status_code=409,
            detail=f"Skill '{skill.name}' is unavailable in the catalog and cannot be registered to an agent",
        )
    agent_db_id = _resolve_agent_db_id(agent, agent_id)
    if request.enabled:
        await attach_agent_resource_with_required_tools(
            db,
            agent_db_id,
            resource_type="skill",
            resource_id=skill.id,
            operation="skill enablement",
        )
    else:
        await detach_agent_resource(
            agent_db_id,
            unassign=lambda: db.unassign_skill(agent_db_id, skill.id),
            not_assigned_detail=f"Skill '{skill_id}' not assigned to agent '{agent_id}'",
            operation="skill disablement",
        )
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    skills = await list_skills(db=db, agent_id=agent_db_id, include_disabled=True)
    updated = next((item for item in skills if item.id == skill.id), None)
    if updated is None:
        raise HTTPException(status_code=500, detail="Updated skill assignment not found")
    agents_map = visible_agent_associations(await db.get_agent_names_by_skill([updated.id]), principal=current_user)
    return SkillResponse(
        **dict(
            _skill_fields(
                updated,
                agents=agents_map.get(updated.id, []),
                current_user=current_user,
                can_edit_custom_skills=True,
                default_skill_ids=frozenset(default_skill_ids_for_new_agents()),
            )
        ),
        files=_file_entry_responses(await updated.list_file_entries(db)),
    )


@router.delete(
    "/agents/{id}/skills/{skill_id}",
    summary="Detach Skill from Agent",
    response_model=MessageResponse,
)
async def detach_skill_from_agent(
    agent_id: AgentIdPath,
    skill_id: SkillIdPath,
    current_user: CurrentUser,
) -> MessageResponse:
    await _require_skill_write(current_user)
    agent = await get_agent_by_id(agent_id)
    db = await get_database()
    skill = await require_skill(db, skill_id, include_disabled=True)
    agent_db_id = _resolve_agent_db_id(agent, agent_id)
    await detach_agent_resource(
        agent_db_id,
        unassign=lambda: db.unassign_skill(agent_db_id, skill.id),
        not_assigned_detail=f"Skill '{skill_id}' not assigned to agent '{agent_id}'",
        operation="skill detachment",
    )
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    return MessageResponse(message=f"Skill '{skill_id}' detached from agent '{agent_id}'")
