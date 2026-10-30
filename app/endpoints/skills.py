"""
Skills API Endpoints.

Exposes the skills catalog (``skills`` + ``skill_files`` tables), tenant CRUD,
content fetch, and per-agent attach/detach via the ``agent_skills`` junction.
Layout parallels ``app/endpoints/artifact_types.py`` (admin guard, CRUD,
agent junction helpers).
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictStr, field_validator, model_validator
from sqlalchemy.exc import IntegrityError

from app.endpoints.catalog_scope import (
    cached_catalog_scope_selection,
    catalog_write_error_boundary,
    get_catalog_principal,
)
from app.endpoints.control_plane_permissions import require_skill_scope_for_machine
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
from framework.database._sqlstate import PG_UNIQUE_VIOLATION, sqlstate
from framework.database.connection import get_database
from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache
from framework.services.admin_audit_log_service import record_audit_event
from framework.services.agent_catalog_service import agent_metadata_read_session, get_active_agent_catalog_entry
from framework.services.agent_tool_requirements import sync_agents_for_tool_skill
from framework.services.catalog_agent_associations import visible_agent_associations
from framework.services.catalog_scope_policy import can_manage_catalog_owner
from framework.services.resource_dependencies import required_resource_names
from framework.skills import Skill, default_skill_ids_for_new_agents, get_skill, list_skill_file_entries, list_skills
from framework.skills.catalog import SKILL_COMPANIONS
from framework.skills.draft import SkillDraftContent, parse_skill_import
from framework.skills.frontmatter import validate_skill_frontmatter
from framework.skills.validation import (
    MAX_DESCRIPTION_LENGTH,
    MAX_SKILL_BODY_LENGTH,
    MAX_SKILL_FILE_PATH_LENGTH,
    validate_skill_description,
    validate_skill_file_path,
    validate_skill_files,
    validate_skill_required_tools,
    validate_skill_tags,
)

router = APIRouter(
    tags=["skills"], dependencies=[Depends(catalog_write_error_boundary), Depends(get_catalog_principal)]
)


async def _require_skill_admin(current_user: AuthenticatedPrincipal) -> None:
    from framework.agents.access import can_access_admin_agents

    if not can_access_admin_agents(current_user):
        raise HTTPException(status_code=403, detail="Tenant admin permission required for skill changes.")
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for skill changes.")


# The brand skill is rendered from brand_profile + tenant_config assets at
# bootstrap and on profile writes. Direct edits via /skills would be
# silently overwritten on the next render — block them and route admins
# to the brand-profile endpoints instead.
_MANAGED_SKILL_NAMES = frozenset({"brand"})
_DEFAULT_NEW_AGENT_SKILL_IDS = frozenset(default_skill_ids_for_new_agents())


def _is_managed_skill(skill: Skill) -> bool:
    return skill.name in _MANAGED_SKILL_NAMES


def _is_custom_skill(skill: Skill) -> bool:
    return bool(skill.created_by_user_id)


def _guard_editable_skill(skill: Skill) -> None:
    if skill.name in _MANAGED_SKILL_NAMES:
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


def _validate_delete_file_paths(value: list[str] | None) -> list[str] | None:
    if value is None:
        return None
    validated: list[str] = []
    seen: set[str] = set()
    for path in value:
        if not isinstance(path, str):
            raise ValueError("delete_files must be strings")
        validated_path = validate_skill_file_path(path)
        if validated_path in seen:
            raise ValueError(f"duplicate delete_files path '{validated_path}'")
        validated.append(validated_path)
        seen.add(validated_path)
    return validated


class SkillCreateRequest(SkillDraftContent):
    """Persist the same exact shape produced by upload and agent drafting."""


class SkillUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: str | None = Field(default=None, max_length=MAX_DESCRIPTION_LENGTH)
    body: str | None = Field(default=None, max_length=MAX_SKILL_BODY_LENGTH)
    tags: list[str] | None = None
    required_tools: list[str] | None = None
    files: dict[str, StrictStr] | None = None
    delete_files: list[StrictStr] | None = None
    expected_revision: int | None = Field(default=None, ge=1)
    frontmatter: dict[str, JsonValue] | None = None

    @field_validator("frontmatter", mode="before")
    @classmethod
    def _validate_frontmatter(cls, value: object) -> dict[str, JsonValue]:
        return validate_skill_frontmatter(value)

    @field_validator("description")
    @classmethod
    def _validate_description(cls, value: str | None) -> str | None:
        return None if value is None else validate_skill_description(value)

    @field_validator("required_tools")
    @classmethod
    def _validate_required_tools(cls, value: list[str] | None) -> list[str] | None:
        return None if value is None else validate_skill_required_tools(value)

    @field_validator("tags")
    @classmethod
    def _validate_tags(cls, value: list[str] | None) -> list[str] | None:
        return None if value is None else validate_skill_tags(value)

    @field_validator("files")
    @classmethod
    def _validate_files(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        return None if value is None else validate_skill_files(value)

    @field_validator("delete_files")
    @classmethod
    def _validate_delete_files(cls, value: list[str] | None) -> list[str] | None:
        return _validate_delete_file_paths(value)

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
            upsert_paths = set(self.files)
            delete_paths = set(self.delete_files)
            overlap = sorted(upsert_paths & delete_paths)
            if overlap:
                raise ValueError(f"Cannot upsert and delete the same skill support file(s): {overlap}")
        return self


class SkillAvailabilityUpdate(ResourceAvailabilityUpdate):
    pass


class SkillRegistrationUpdate(ResourceAvailabilityUpdate):
    pass


class SkillImportPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    files: dict[str, StrictStr] = Field(min_length=1)

    @field_validator("files")
    @classmethod
    def _validate_upload_paths(cls, files: dict[str, str]) -> dict[str, str]:
        for path in files:
            if not path or path.startswith("/") or "\\" in path:
                raise ValueError(f"Upload path '{path}' must be a relative POSIX path")
            if len(path) > MAX_SKILL_FILE_PATH_LENGTH:
                raise ValueError(f"Upload path '{path}' exceeds {MAX_SKILL_FILE_PATH_LENGTH} chars")
            if any(part in {"", ".", ".."} for part in path.split("/")):
                raise ValueError(f"Upload path '{path}' must not contain empty, '.', or '..' segments")
        return files


def _require_skill_machine_write_scope(current_user: AuthenticatedPrincipal) -> None:
    require_skill_scope_for_machine(current_user, "skills:write")


async def _require_skill_write(current_user: AuthenticatedPrincipal) -> None:
    """Tenant-admin write gate for catalog availability and agent skill junction ops."""
    await _require_skill_admin(current_user)
    _require_skill_machine_write_scope(current_user)


async def _require_skill_authoring(current_user: AuthenticatedPrincipal) -> None:
    """Skill definition creation/import belongs to the admin control plane."""
    await _require_skill_write(current_user)


async def _require_skill_mutation(skill: Skill, current_user: AuthenticatedPrincipal) -> bool:
    """Existing creator ownership cannot bypass admin-only definition changes."""
    await _require_skill_write(current_user)
    return True


def _can_edit_skill(skill: Skill, *, current_user: AuthenticatedPrincipal, is_admin: bool) -> bool:
    if not _is_custom_skill(skill) or _is_managed_skill(skill):
        return False
    try:
        _require_skill_machine_write_scope(current_user)
    except HTTPException:
        return False
    from framework.agents.access import can_access_admin_agents

    return is_admin and can_access_admin_agents(current_user) and can_manage_catalog_owner(skill.owner_scope)


def _skill_to_dict(
    skill: Skill,
    *,
    agents: list[str],
    include_body: bool = False,
    current_user: AuthenticatedPrincipal,
    is_admin: bool,
) -> dict:
    managed = _is_managed_skill(skill)
    custom = _is_custom_skill(skill)
    result = {
        "id": skill.id,
        "name": skill.name,
        "description": skill.description,
        "tags": list(skill.tags),
        "required_tools": sorted(skill.required_tools),
        "required_skills": list(SKILL_COMPANIONS.get(skill.name, ())),
        "required_artifacts": required_resource_names("skill", skill.name, "artifact"),
        "available": skill.is_available,
        "available_in_catalog": skill.is_available_in_catalog,
        "registered_to_agent": skill.is_registered_to_agent,
        "origin": "custom" if custom else "system",
        "editable": _can_edit_skill(skill, current_user=current_user, is_admin=is_admin),
        "managed": managed,
        "created_by_user_id": skill.created_by_user_id,
        "created_at": skill.created_at,
        "updated_at": skill.updated_at,
        "revision": skill.revision,
        "owner_scope": skill.owner_scope.model_dump() if skill.owner_scope is not None else None,
        "agents": agents,
        "default_for_new_agent": skill.id in _DEFAULT_NEW_AGENT_SKILL_IDS,
    }
    if include_body:
        result["body"] = skill.body
        result["frontmatter"] = skill.frontmatter
    return result


async def _skill_response_item(
    db,
    skill: Skill,
    *,
    agents: list[str],
    current_user: AuthenticatedPrincipal,
    is_admin: bool,
    include_body: bool = False,
    include_files: bool = False,
    file_entries: list[dict] | None = None,
) -> dict:
    item = _skill_to_dict(
        skill,
        agents=agents,
        include_body=include_body,
        current_user=current_user,
        is_admin=is_admin,
    )
    if include_files:
        item["files"] = file_entries if file_entries is not None else await skill.list_file_entries(db)
    return item


async def _skill_detail_dict(
    db,
    skill: Skill,
    *,
    current_user: AuthenticatedPrincipal,
    is_admin: bool | None = None,
    agents: list[str] | None = None,
    file_entries: list[dict] | None = None,
) -> dict:
    """Detail payload: skill metadata, full body, the support-file listing
    (path + byte size, sorted, excludes SKILL.md), and the agent names this
    skill is bound to via ``agent_skills``. Empty lists for single-file or
    unbound skills."""
    if is_admin is None:
        is_admin = (
            _is_custom_skill(skill)
            and not _is_managed_skill(skill)
            and await is_tenant_admin_principal(
                current_user,
                detail="Tenant admin permission required for skill changes.",
            )
        )
    if agents is None:
        agents_map = visible_agent_associations(await db.get_agent_names_by_skill([skill.id]), principal=current_user)
        agents = agents_map.get(skill.id, [])
    return await _skill_response_item(
        db,
        skill,
        agents=agents,
        current_user=current_user,
        is_admin=is_admin,
        include_body=True,
        include_files=True,
        file_entries=file_entries,
    )


@router.get("/skills", summary="List All Skills")
async def get_skills(
    include_files: Annotated[bool, Query(description="Include support-file metadata for each skill")] = False,
    include_disabled: Annotated[bool, Query(description="Include globally disabled skills")] = False,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    if include_disabled:
        await _require_skill_admin(current_user)
    db = await get_database()
    async with db.async_session_factory() as session:
        skills = await list_skills(db=db, include_disabled=include_disabled, session=session)
        skill_ids = [skill.id for skill in skills]
        agents_map = visible_agent_associations(
            await db.get_agent_names_by_skill(skill_ids, session=session), principal=current_user
        )
        file_entries_by_skill = await list_skill_file_entries(db, skill_ids, session=session) if include_files else {}
    is_admin = bool(
        any(_is_custom_skill(skill) and not _is_managed_skill(skill) for skill in skills)
        and await is_tenant_admin_principal(
            current_user,
            detail="Tenant admin permission required for skill changes.",
        )
    )
    result = []
    for skill in skills:
        result.append(
            await _skill_response_item(
                db,
                skill,
                agents=agents_map.get(skill.id, []),
                current_user=current_user,
                is_admin=is_admin,
                include_files=include_files,
                file_entries=file_entries_by_skill[skill.id] if include_files else None,
            )
        )
    return result


@router.post(
    "/skills/import-preview",
    summary="Parse Skill Upload",
    response_model=SkillDraftContent,
)
async def preview_skill_import(
    request: SkillImportPreviewRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> SkillDraftContent:
    """Parse one uploaded skill directory or Markdown file without persisting it."""
    await _require_skill_authoring(current_user)
    try:
        return parse_skill_import(request.files)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/skills/{id_or_name}", summary="Get Skill Details")
async def get_skill_details(
    id_or_name: str = Path(..., description="Skill id or name"),
    include_disabled: Annotated[bool, Query(description="Allow reading a globally disabled skill")] = False,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    if include_disabled:
        await _require_skill_admin(current_user)
    db = await get_database()
    async with db.async_session_factory() as session:
        skill = await get_skill(db, id_or_name, include_disabled=include_disabled, session=session)
        if skill is None:
            raise HTTPException(status_code=404, detail=f"Skill '{id_or_name}' not found")
        agents_map = visible_agent_associations(
            await db.get_agent_names_by_skill([skill.id], session=session), principal=current_user
        )
        files_map = await list_skill_file_entries(db, [skill.id], session=session)
    return await _skill_detail_dict(
        db, skill, current_user=current_user, agents=agents_map.get(skill.id, []), file_entries=files_map[skill.id]
    )


@router.get(
    "/skills/{id_or_name}/content",
    summary="Get Skill Content",
)
async def get_skill_content(
    id_or_name: str = Path(..., description="Skill id or name"),
    file_path: str | None = Query(None, description="Relative path to a support file within the skill"),
    include_disabled: Annotated[bool, Query(description="Allow reading a globally disabled skill")] = False,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    if include_disabled:
        await _require_skill_admin(current_user)
    db = await get_database()
    async with db.async_session_factory() as session:
        skill = await get_skill(
            db, id_or_name, include_disabled=include_disabled, include_body=not bool(file_path), session=session
        )
        if skill is None:
            raise HTTPException(status_code=404, detail=f"Skill '{id_or_name}' not found")
        try:
            if file_path:
                content = await skill.load_content(db, file_path=file_path, session=session)
            else:
                files = await skill._list_file_paths(db, session=session)
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e)) from None
    if not file_path:
        content = skill.body_with_file_listing(files)
    return {"id": skill.id, "name": skill.name, "file_path": file_path, "content": content}


@router.post("/skills", summary="Create Skill")
async def create_skill(
    request: SkillCreateRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    *,
    http_request: Request,
):
    await _require_skill_authoring(current_user)
    selection = cached_catalog_scope_selection(http_request, current_user)
    if selection is None and selected_scope_headers_present(http_request):
        selection = await resolve_admin_scope_selection(http_request, current_user, scope_label="Skill creation")
    creation_scope_path = tuple(segment.ref for segment in selection[1].segments) if selection is not None else ()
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
    if await get_skill(db, request.name, include_disabled=True) is not None:
        raise HTTPException(status_code=409, detail=f"Skill '{request.name}' already exists.")
    try:
        row = await db.create_db_skill(
            name=request.name,
            description=request.description,
            body=request.body,
            tags=request.tags,
            required_tools=request.required_tools,
            frontmatter=request.frontmatter,
            files=request.files,
            created_by_user_id=current_user.user_id,
            creation_scope_path=creation_scope_path,
        )
    except IntegrityError as exc:
        if sqlstate(exc) != PG_UNIQUE_VIOLATION:
            raise
        raise HTTPException(
            status_code=409,
            detail=f"Skill '{request.name}' already exists or was previously deleted.",
        ) from exc
    skill = await get_skill(db, row["id"], include_disabled=True)
    if skill is None:
        raise HTTPException(status_code=500, detail="Created row not found")
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    response = await _skill_detail_dict(db, skill, current_user=current_user, is_admin=False)
    await record_audit_event(
        tenant_name=current_user.tenant_name,
        actor_user_id=current_user.user_id,
        actor_principal_type=current_user.principal_type,
        action="skill.create",
        resource_type="skill",
        resource_id=skill.id,
        before=None,
        after=response,
    )
    return response


@router.put("/skills/{id_or_name}", summary="Update Skill")
async def update_skill(
    request: SkillUpdateRequest,
    id_or_name: str = Path(..., description="Skill id or name"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Update an editable skill's scalar fields, support files, and required tools.

    Whenever the caller asserts a ``required_tools`` set (``required_tools is
    not None``), this re-runs the idempotent skill→tool convergence for every
    agent currently holding the skill so a required tool is assigned (otherwise
    ``filter_skills_for_available_tools`` would silently drop the skill from
    those agents' ``<available_skills>`` catalog). Convergence is driven by
    actual agent state, not the request delta: the pass is a no-op for agents
    that already have the tools and adds any that are missing. The skill row is
    written first; if a required tool is missing or inactive for the tenant,
    convergence raises and this endpoint returns HTTP 409 — the row stays
    updated, so the admin activates the tool and re-PUTs the same
    ``required_tools`` to converge successfully (matching the KB/artifact attach
    contract). A same-value retry must still converge, so convergence is never
    short-circuited on an unchanged value.
    """
    db = await get_database()
    skill = await get_skill(db, id_or_name, include_disabled=True)
    if skill is None:
        raise HTTPException(status_code=404, detail=f"Skill '{id_or_name}' not found.")
    _guard_editable_skill(skill)
    is_admin = await _require_skill_mutation(skill, current_user)
    if request.required_tools is not None and not is_admin:
        await _require_skill_admin(current_user)
        is_admin = True
    before = await _skill_detail_dict(db, skill, current_user=current_user, is_admin=is_admin)
    if request.expected_revision is not None and skill.revision != request.expected_revision:
        raise HTTPException(
            status_code=409,
            detail={"message": "Skill revision conflict", "current_revision": skill.revision},
        )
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
    if updated is None:
        fresh = await get_skill(db, skill.id, include_disabled=True)
        if fresh is None:
            raise HTTPException(status_code=404, detail=f"Skill '{id_or_name}' not found.")
        if request.expected_revision is not None:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "Skill revision conflict",
                    "current_revision": fresh.revision,
                },
            )
        raise HTTPException(status_code=500, detail="Skill update failed")
    # The row is already persisted, so the tenant-scoped prompt block + runtime
    # tool caches MUST be invalidated regardless of the convergence outcome. If a
    # required tool is missing/inactive, convergence raises HTTP 409, but the
    # persisted change (and any agents that already converged) must still be
    # reflected in the caches — otherwise the stale ``available_skills`` catalog
    # keeps serving the pre-update state.
    try:
        if request.required_tools is not None:
            for agent_db_id in await db.get_agent_ids_by_skill([skill.id]):
                await attach_agent_resource_with_required_tools(
                    db,
                    agent_db_id,
                    resource_type="skill",
                    resource_id=skill.id,
                    operation="skill requirement convergence",
                )
            try:
                await sync_agents_for_tool_skill(db, skill.name)
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
    finally:
        if request.required_tools is not None:
            await invalidate_tenant_runtime_caches(tools=True, operation="skill requirement update")
        invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    fresh = await get_skill(db, skill.id, include_disabled=True)
    if fresh is None:
        raise HTTPException(status_code=500, detail="Updated row not found")
    response = await _skill_detail_dict(db, fresh, current_user=current_user, is_admin=is_admin)
    await record_audit_event(
        tenant_name=current_user.tenant_name,
        actor_user_id=current_user.user_id,
        actor_principal_type=current_user.principal_type,
        action="skill.update",
        resource_type="skill",
        resource_id=skill.id,
        before=before,
        after=response,
    )
    return response


@router.delete("/skills/{id_or_name}", summary="Delete Skill", response_model=MessageResponse)
async def delete_skill(
    id_or_name: str = Path(..., description="Skill id or name"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    db = await get_database()
    skill = await get_skill(db, id_or_name, include_disabled=True)
    if skill is None:
        raise HTTPException(status_code=404, detail=f"Skill '{id_or_name}' not found.")
    _guard_editable_skill(skill)
    is_admin = await _require_skill_mutation(skill, current_user)
    before = await _skill_detail_dict(db, skill, current_user=current_user, is_admin=is_admin)
    await db.delete_db_skill(skill.id)
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    await invalidate_tenant_runtime_caches(tools=False, operation="skill deletion")
    await record_audit_event(
        tenant_name=current_user.tenant_name,
        actor_user_id=current_user.user_id,
        actor_principal_type=current_user.principal_type,
        action="skill.delete",
        resource_type="skill",
        resource_id=skill.id,
        before=before,
        after=None,
    )
    return MessageResponse(message=f"Skill '{skill.name}' deleted.")


@router.patch("/skills/{id_or_name}/enabled", summary="Set Skill Availability")
async def update_skill_availability(
    request: SkillAvailabilityUpdate,
    id_or_name: str = Path(..., description="Skill id or name"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    await _require_skill_write(current_user)
    db = await get_database()
    skill = await get_skill(db, id_or_name, include_disabled=True)
    if skill is None:
        raise HTTPException(status_code=404, detail=f"Skill '{id_or_name}' not found.")
    before = await _skill_detail_dict(db, skill, current_user=current_user, is_admin=True)
    row = await db.set_db_skill_available(skill.id, request.enabled)
    if not row:
        raise HTTPException(status_code=404, detail=f"Skill '{id_or_name}' not found.")
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    await invalidate_tenant_runtime_caches(tools=False, operation="skill availability update")
    fresh = await get_skill(db, skill.id, include_disabled=True)
    if fresh is None:
        raise HTTPException(status_code=500, detail="Updated row not found")
    response = await _skill_detail_dict(db, fresh, current_user=current_user, is_admin=True)
    await record_audit_event(
        tenant_name=current_user.tenant_name,
        actor_user_id=current_user.user_id,
        actor_principal_type=current_user.principal_type,
        action="skill.availability.update",
        resource_type="skill",
        resource_id=skill.id,
        before=before,
        after=response,
    )
    return response


@router.get(
    "/agents/{id}/skills",
    summary="List Agent Skills",
)
async def get_agent_skills(
    id: str = Path(..., description="The agent ID"),
    include_disabled: Annotated[bool, Query(description="Include disabled agent-skill assignments")] = False,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    if include_disabled:
        await _require_skill_admin(current_user)
    db = await get_database()
    async with agent_metadata_read_session(db, agent_id=id) as session:
        agent = await get_active_agent_catalog_entry(id, session=session)
        agent_db_id = _resolve_agent_db_id(agent, id)
        skills = await list_skills(db=db, agent_id=agent_db_id, include_disabled=include_disabled, session=session)
        agents_map = visible_agent_associations(
            await db.get_agent_names_by_skill([s.id for s in skills], session=session), principal=current_user
        )
        file_entries_by_skill = await list_skill_file_entries(db, [s.id for s in skills], session=session)
    is_admin = bool(
        any(_is_custom_skill(skill) and not _is_managed_skill(skill) for skill in skills)
        and await is_tenant_admin_principal(
            current_user,
            detail="Tenant admin permission required for skill changes.",
        )
    )
    result = []
    for skill in skills:
        result.append(
            await _skill_response_item(
                db,
                skill,
                agents=agents_map.get(skill.id, []),
                current_user=current_user,
                is_admin=is_admin,
                include_files=True,
                file_entries=file_entries_by_skill[skill.id],
            )
        )
    return result


@router.post(
    "/agents/{id}/skills/{skill_id}",
    summary="Attach Skill to Agent",
    response_model=MessageResponse,
)
async def attach_skill_to_agent(
    id: str = Path(..., description="The agent ID"),
    skill_id: str = Path(..., description="Skill ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    await _require_skill_write(current_user)
    agent = await get_agent_by_id(id)
    db = await get_database()
    skill = await get_skill(db, skill_id, include_disabled=True)
    if skill is None:
        raise HTTPException(status_code=404, detail=f"Skill '{skill_id}' not found")
    if not skill.is_available_in_catalog:
        raise HTTPException(
            status_code=409,
            detail=f"Skill '{skill.name}' is unavailable in the catalog and cannot be registered to an agent",
        )
    agent_db_id = _resolve_agent_db_id(agent, id)
    await attach_agent_resource_with_required_tools(
        db,
        agent_db_id,
        resource_type="skill",
        resource_id=skill.id,
        operation="skill attachment",
    )
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    return MessageResponse(message=f"Skill '{skill_id}' attached to agent '{id}'")


@router.patch(
    "/agents/{id}/skills/{skill_id}/enabled",
    summary="Set Agent Skill Registration",
)
async def update_agent_skill_registration(
    request: SkillRegistrationUpdate,
    id: str = Path(..., description="The agent ID"),
    skill_id: str = Path(..., description="Skill ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    await _require_skill_write(current_user)
    agent = await get_agent_by_id(id)
    db = await get_database()
    skill = await get_skill(db, skill_id, include_disabled=True)
    if skill is None:
        raise HTTPException(status_code=404, detail=f"Skill '{skill_id}' not found")
    if request.enabled and not skill.is_available_in_catalog:
        raise HTTPException(
            status_code=409,
            detail=f"Skill '{skill.name}' is unavailable in the catalog and cannot be registered to an agent",
        )
    agent_db_id = _resolve_agent_db_id(agent, id)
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
            not_assigned_detail=f"Skill '{skill_id}' not assigned to agent '{id}'",
            operation="skill disablement",
        )
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    skills = await list_skills(db=db, agent_id=agent_db_id, include_disabled=True)
    updated = next((item for item in skills if item.id == skill.id), None)
    if updated is None:
        raise HTTPException(status_code=500, detail="Updated skill assignment not found")
    agents_map = visible_agent_associations(await db.get_agent_names_by_skill([updated.id]), principal=current_user)
    return await _skill_response_item(
        db,
        updated,
        agents=agents_map.get(updated.id, []),
        current_user=current_user,
        is_admin=True,
        include_files=True,
    )


@router.delete(
    "/agents/{id}/skills/{skill_id}",
    summary="Detach Skill from Agent",
    response_model=MessageResponse,
)
async def detach_skill_from_agent(
    id: str = Path(..., description="The agent ID"),
    skill_id: str = Path(..., description="Skill ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    await _require_skill_write(current_user)
    agent = await get_agent_by_id(id)
    db = await get_database()
    skill = await get_skill(db, skill_id, include_disabled=True)
    if skill is None:
        raise HTTPException(status_code=404, detail=f"Skill '{skill_id}' not found")
    agent_db_id = _resolve_agent_db_id(agent, id)
    await detach_agent_resource(
        agent_db_id,
        unassign=lambda: db.unassign_skill(agent_db_id, skill.id),
        not_assigned_detail=f"Skill '{skill_id}' not assigned to agent '{id}'",
        operation="skill detachment",
    )
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    return MessageResponse(message=f"Skill '{skill_id}' detached from agent '{id}'")
