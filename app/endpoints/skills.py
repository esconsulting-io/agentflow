"""
Skills API Endpoints.

Exposes the skills catalog (``skills`` + ``skill_files`` tables): list, detail, support files, upload preview,
create, partial update (including catalog availability), and delete. Agent assignment
(``/agents/{agent_id}/skills``) is built by ``agent_assignment_router``. Errors are ``ApiError`` bodies.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Request, Response, status
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, JsonValue, StrictBool, StrictStr, model_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api_errors import ApiError, api_error_responses
from app.endpoints.agent_assignment_routes import AgentAssignmentSpec, AgentId, agent_assignment_router
from app.endpoints.catalog_scope import (
    cached_catalog_scope_selection,
    catalog_write_error_boundary,
    get_catalog_principal,
)
from app.endpoints.control_plane_permissions import has_skill_scope_for_machine
from app.endpoints.principal_guards import is_tenant_admin_principal
from app.endpoints.resource_models import CatalogResourceBase, ResourceAgentRef
from app.endpoints.scope_selection import resolve_admin_scope_selection
from app.endpoints.shared import (
    REQUEST_ID_LIST_MAX_ITEMS,
    invalidate_agent_resource_runtime_cache,
    invalidate_tenant_runtime_caches,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from app.scope_headers import selected_scope_headers_present
from framework.agents.access import can_access_admin_agents
from framework.database._sqlstate import PG_UNIQUE_VIOLATION, sqlstate
from framework.database.connection import get_database
from framework.database.errors import AgentsNotFoundError
from framework.database.postgresql import PostgreSQLDatabase
from framework.plugins.contracts import ScopeRef
from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache
from framework.services.admin_audit_log_service import record_audit_event
from framework.services.agent_resource_tool_requirements import attach_agent_resource_with_required_tools
from framework.services.agent_tool_requirements import RequiredResourceError
from framework.services.brand_profile_service import BRAND_SKILL_NAME
from framework.services.catalog_agent_associations import AgentRef, visible_agent_associations
from framework.services.catalog_scope_policy import can_manage_catalog_owner
from framework.skills import (
    Skill,
    SkillFileEntry,
    SkillFileNotFoundError,
    default_skill_ids_for_new_agents,
    get_skill_by_id,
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
    SkillName,
    SkillRequiredTools,
    SkillTags,
    SkillUploadPath,
    validate_skill_file_path,
)
from framework.utils.db_session import session_scope

router = APIRouter(
    tags=["skills"], dependencies=[Depends(catalog_write_error_boundary), Depends(get_catalog_principal)]
)

_SKILL_ADMIN_MESSAGE = "Tenant admin permission required for skill changes."

CurrentUser = Annotated[AuthenticatedPrincipal, Depends(get_current_user)]
SkillIdPath = Annotated[UUID, Path(description="The skill id")]
SkillFilePath = Annotated[
    str, Path(description="Relative path of a support file"), AfterValidator(validate_skill_file_path)
]


def _validate_unique_agent_ids(agent_ids: list[str]) -> list[str]:
    if len(set(agent_ids)) != len(agent_ids):
        raise ValueError("agent_ids must not repeat an agent")
    return agent_ids


class SkillCreateRequest(SkillDraftContent):
    """A skill draft plus the agents to assign it to in the same transaction."""

    agent_ids: Annotated[list[AgentId], AfterValidator(_validate_unique_agent_ids)] = Field(
        default_factory=list, max_length=REQUEST_ID_LIST_MAX_ITEMS
    )


class SkillUpdateRequest(BaseModel):
    """Partial update. System and managed skills accept only ``available``."""

    model_config = ConfigDict(extra="forbid")

    description: SkillDescription | None = None
    body: str | None = Field(default=None, max_length=MAX_SKILL_BODY_LENGTH)
    tags: SkillTags | None = None
    required_tools: SkillRequiredTools | None = None
    files: SkillFiles | None = None
    delete_files: SkillDeleteFilePaths | None = None
    frontmatter: SkillFrontmatter | None = None
    available: StrictBool | None = None
    expected_revision: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _validate_file_patch_conflicts(self) -> SkillUpdateRequest:
        if not self.changes_definition and self.available is None:
            raise ValueError("At least one skill field change must be provided")
        if self.files and self.delete_files:
            overlap = sorted(set(self.files) & set(self.delete_files))
            if overlap:
                raise ValueError(f"Cannot upsert and delete the same skill support file(s): {overlap}")
        return self

    @property
    def changes_definition(self) -> bool:
        """Whether the update touches the skill definition (anything besides ``available``)."""
        return (
            self.description is not None
            or self.body is not None
            or self.tags is not None
            or self.required_tools is not None
            or self.frontmatter is not None
            or bool(self.files)
            or bool(self.delete_files)
        )


class SkillPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    files: dict[SkillUploadPath, StrictStr] = Field(min_length=1)


class SkillFileEntryResponse(BaseModel):
    path: str
    size: int


class _SkillFields(CatalogResourceBase):
    """The skill fields shared by ``SkillSummary`` and ``SkillDetail``, which differ only in ``files``."""

    revision: int
    owner_scope: ScopeRef | None
    tags: list[str]
    required_tools: list[str]
    required_skills: list[str]
    required_artifacts: list[str]
    managed: bool = Field(description="Edited through a dedicated API (the brand skill), not skill CRUD.")


class SkillSummary(_SkillFields):
    """A catalog row; ``files`` is present only when the route includes support-file metadata."""

    files: list[SkillFileEntryResponse] | None = None


class SkillDetail(_SkillFields):
    """A skill summary plus its body, frontmatter, and support-file listing."""

    body: str
    frontmatter: dict[str, JsonValue]
    files: list[SkillFileEntryResponse]


class SkillFile(BaseModel):
    """One support file of a skill."""

    path: str
    content: str


async def _is_skill_admin(current_user: AuthenticatedPrincipal) -> bool:
    return can_access_admin_agents(current_user) and await is_tenant_admin_principal(
        current_user, detail=_SKILL_ADMIN_MESSAGE
    )


def _permission_denied() -> ApiError:
    return ApiError(status.HTTP_403_FORBIDDEN, "permission_denied", _SKILL_ADMIN_MESSAGE)


async def _require_skill_admin(current_user: AuthenticatedPrincipal) -> None:
    if not await _is_skill_admin(current_user):
        raise _permission_denied()


async def _require_skill_write(current_user: AuthenticatedPrincipal) -> None:
    """Tenant-admin write gate for skill definitions, catalog availability, and agent assignments."""
    if not (await _is_skill_admin(current_user) and has_skill_scope_for_machine(current_user, "skills:write")):
        raise _permission_denied()


def _skill_not_found(skill_id: UUID | str) -> ApiError:
    return ApiError(
        status.HTTP_404_NOT_FOUND, "skill_not_found", f"Skill '{skill_id}' not found.", {"skill_id": str(skill_id)}
    )


async def _require_visible_skill(
    db: PostgreSQLDatabase,
    skill_id: UUID,
    *,
    current_user: AuthenticatedPrincipal,
    include_body: bool,
    session: AsyncSession,
) -> Skill:
    """A skill the caller may read: paused skills are visible to skill admins only."""
    skill = await get_skill_by_id(db, skill_id, include_unavailable=True, include_body=include_body, session=session)
    if skill is None or (not skill.is_available_in_catalog and not await _is_skill_admin(current_user)):
        raise _skill_not_found(skill_id)
    return skill


async def _require_any_skill(db: PostgreSQLDatabase, skill_id: UUID) -> Skill:
    """A skill for a caller that passed the write gate, paused or not."""
    skill = await get_skill_by_id(db, skill_id, include_unavailable=True)
    if skill is None:
        raise _skill_not_found(skill_id)
    return skill


def _is_managed_skill(skill: Skill) -> bool:
    """The brand skill is rendered from the brand profile; direct skill edits would be overwritten."""
    return skill.name == BRAND_SKILL_NAME


def _guard_editable_definition(skill: Skill) -> None:
    if _is_managed_skill(skill):
        raise ApiError(
            status.HTTP_409_CONFLICT,
            "skill_not_editable",
            f"Skill '{skill.name}' is managed via /brand-profile. Edit the structured profile instead.",
        )
    if skill.is_system_skill:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            "skill_not_editable",
            f"Skill '{skill.name}' is a system skill; only its availability can change.",
        )
    if not can_manage_catalog_owner(skill.owner_scope):
        raise ApiError(
            status.HTTP_403_FORBIDDEN,
            "permission_denied",
            "Skill definition can only be edited at its creation scope.",
        )


async def _can_edit_custom_skills(current_user: AuthenticatedPrincipal, skills: Sequence[Skill]) -> bool:
    """Whether the caller is a tenant admin, asked only when some listed skill is an editable custom skill."""
    return any(not skill.is_system_skill and not _is_managed_skill(skill) for skill in skills) and (
        await is_tenant_admin_principal(current_user, detail=_SKILL_ADMIN_MESSAGE)
    )


def _can_edit_skill(skill: Skill, *, current_user: AuthenticatedPrincipal, can_edit_custom_skills: bool) -> bool:
    return (
        can_edit_custom_skills
        and not skill.is_system_skill
        and not _is_managed_skill(skill)
        and has_skill_scope_for_machine(current_user, "skills:write")
        and can_access_admin_agents(current_user)
        and can_manage_catalog_owner(skill.owner_scope)
    )


def _summary_values(
    skill: Skill,
    *,
    agents: list[AgentRef],
    current_user: AuthenticatedPrincipal,
    can_edit_custom_skills: bool,
    default_skill_ids: frozenset[str],
) -> dict[str, Any]:
    """The ``SkillSummary`` fields of one skill, without ``files``."""
    return {
        "id": skill.id,
        "name": skill.name,
        "description": skill.description,
        "source": "system" if skill.is_system_skill else "custom",
        "available": skill.is_available_in_catalog,
        "editable": _can_edit_skill(skill, current_user=current_user, can_edit_custom_skills=can_edit_custom_skills),
        "default_for_new_agent": skill.id in default_skill_ids,
        "agents": [ResourceAgentRef(id=agent.id, name=agent.name) for agent in agents],
        "created_at": skill.created_at,
        "updated_at": skill.updated_at,
        "revision": skill.revision,
        "owner_scope": skill.owner_scope,
        "tags": list(skill.tags),
        "required_tools": sorted(skill.required_tools),
        "required_skills": sorted(skill.required_skills),
        "required_artifacts": sorted(skill.required_artifacts),
        "managed": _is_managed_skill(skill),
    }


def _file_entry_responses(entries: list[SkillFileEntry]) -> list[SkillFileEntryResponse]:
    return [SkillFileEntryResponse(path=entry.path, size=entry.size) for entry in entries]


async def _load_summaries(
    db: PostgreSQLDatabase,
    *,
    current_user: AuthenticatedPrincipal,
    include_files: bool,
    agent_id: str | None = None,
    include_unavailable: bool,
    name: str | None = None,
    session: AsyncSession | None = None,
) -> list[SkillSummary]:
    """Catalog or agent-assigned summaries with their agents (and support files), in one session."""
    async with session_scope(db, session) as session:
        skills = await list_skills(
            db=db,
            agent_id=agent_id,
            include_unavailable=include_unavailable,
            names=None if name is None else [name],
            session=session,
        )
        skill_ids = [skill.id for skill in skills]
        agents_by_skill = visible_agent_associations(
            await db.get_agent_refs_by_skill(skill_ids, session=session), principal=current_user
        )
        file_entries_by_skill = await list_skill_file_entries(db, skill_ids, session=session) if include_files else None
    can_edit_custom_skills = await _can_edit_custom_skills(current_user, skills)
    default_skill_ids = frozenset(default_skill_ids_for_new_agents())
    summaries: list[SkillSummary] = []
    for skill in skills:
        values = _summary_values(
            skill,
            agents=agents_by_skill[skill.id],
            current_user=current_user,
            can_edit_custom_skills=can_edit_custom_skills,
            default_skill_ids=default_skill_ids,
        )
        if file_entries_by_skill is None:
            summaries.append(SkillSummary(**values))
        else:
            summaries.append(SkillSummary(**values, files=_file_entry_responses(file_entries_by_skill[skill.id])))
    return summaries


async def _load_detail_parts(
    db: PostgreSQLDatabase, skill: Skill, *, session: AsyncSession | None = None
) -> tuple[list[AgentRef], list[SkillFileEntry]]:
    """The assigned agents (before visibility filtering) and support-file listing of one skill."""
    agents = (await db.get_agent_refs_by_skill([skill.id], session=session))[skill.id]
    return agents, await skill.list_file_entries(db, session=session)


def _skill_detail_response(
    skill: Skill,
    *,
    agents: list[AgentRef],
    file_entries: list[SkillFileEntry],
    current_user: AuthenticatedPrincipal,
    can_edit_custom_skills: bool,
) -> SkillDetail:
    """Detail payload: metadata, full body, frontmatter, support-file listing, and the visible assigned agents."""
    visible_agents = visible_agent_associations({skill.id: agents}, principal=current_user)[skill.id]
    return SkillDetail(
        **_summary_values(
            skill,
            agents=visible_agents,
            current_user=current_user,
            can_edit_custom_skills=can_edit_custom_skills,
            default_skill_ids=frozenset(default_skill_ids_for_new_agents()),
        ),
        body=skill.require_body(),
        frontmatter=skill.require_frontmatter(),
        files=_file_entry_responses(file_entries),
    )


async def _skill_detail_for_writer(
    db: PostgreSQLDatabase, skill: Skill, *, current_user: AuthenticatedPrincipal
) -> SkillDetail:
    """Detail for a caller that passed the write gate, so custom-skill edit rights are theirs."""
    agents, file_entries = await _load_detail_parts(db, skill)
    return _skill_detail_response(
        skill, agents=agents, file_entries=file_entries, current_user=current_user, can_edit_custom_skills=True
    )


async def _written_skill_detail(
    db: PostgreSQLDatabase, skill_id: UUID, *, current_user: AuthenticatedPrincipal
) -> SkillDetail:
    """Detail of a skill the caller just wrote."""
    skill = await get_skill_by_id(db, skill_id, include_unavailable=True)
    if skill is None:
        raise RuntimeError(f"Skill '{skill_id}' disappeared after a committed write")
    return await _skill_detail_for_writer(db, skill, current_user=current_user)


async def _record_skill_audit(
    current_user: AuthenticatedPrincipal,
    *,
    action: Literal["skill.create", "skill.update", "skill.delete"],
    skill_id: str,
    before: SkillDetail | None,
    after: SkillDetail | None,
) -> None:
    await record_audit_event(
        tenant_name=current_user.tenant_name,
        actor_user_id=current_user.user_id,
        actor_principal_type=current_user.principal_type,
        action=action,
        resource_type="skill",
        resource_id=skill_id,
        before=None if before is None else before.model_dump(mode="json"),
        after=None if after is None else after.model_dump(mode="json"),
    )


@router.get(
    "/skills",
    summary="List skills",
    response_model=list[SkillSummary],
    response_model_exclude_unset=True,
    responses=api_error_responses(403),
)
async def list_catalog_skills(
    current_user: CurrentUser,
    include_files: Annotated[bool, Query(description="Include support-file metadata for each skill")] = False,
    include_unavailable: Annotated[bool, Query(description="Include skills paused in the catalog")] = False,
    name: Annotated[SkillName | None, Query(description="Only the skill with this exact name")] = None,
) -> list[SkillSummary]:
    if include_unavailable:
        await _require_skill_admin(current_user)
    return await _load_summaries(
        await get_database(),
        current_user=current_user,
        include_files=include_files,
        include_unavailable=include_unavailable,
        name=name,
    )


@router.post(
    "/skills/preview",
    summary="Parse a skill upload without saving it",
    response_model=SkillDraftContent,
    responses=api_error_responses(403),
)
async def preview_skill(request: SkillPreviewRequest, current_user: CurrentUser) -> SkillDraftContent:
    """Parse one uploaded skill directory or Markdown file without persisting it.

    An upload that does not parse returns 422 ``skill_import_invalid``; malformed request bodies keep FastAPI's 422.
    """
    await _require_skill_write(current_user)
    try:
        return parse_skill_import(request.files)
    except ValueError as exc:
        raise ApiError(status.HTTP_422_UNPROCESSABLE_CONTENT, "skill_import_invalid", str(exc)) from exc


@router.get(
    "/skills/{skill_id}",
    summary="Get a skill",
    response_model=SkillDetail,
    responses=api_error_responses(404),
)
async def get_skill_detail(skill_id: SkillIdPath, current_user: CurrentUser) -> SkillDetail:
    db = await get_database()
    async with db.async_session_factory() as session:
        skill = await _require_visible_skill(
            db, skill_id, current_user=current_user, include_body=True, session=session
        )
        agents, file_entries = await _load_detail_parts(db, skill, session=session)
    return _skill_detail_response(
        skill,
        agents=agents,
        file_entries=file_entries,
        current_user=current_user,
        can_edit_custom_skills=await _can_edit_custom_skills(current_user, [skill]),
    )


@router.get(
    "/skills/{skill_id}/files/{file_path:path}",
    summary="Get one support file of a skill",
    response_model=SkillFile,
    responses=api_error_responses(404),
)
async def get_skill_file(skill_id: SkillIdPath, file_path: SkillFilePath, current_user: CurrentUser) -> SkillFile:
    db = await get_database()
    async with db.async_session_factory() as session:
        skill = await _require_visible_skill(
            db, skill_id, current_user=current_user, include_body=False, session=session
        )
        try:
            content = await skill.load_content(db, file_path=file_path, session=session)
        except SkillFileNotFoundError as exc:
            raise ApiError(
                status.HTTP_404_NOT_FOUND,
                "skill_file_not_found",
                str(exc),
                {"skill_id": skill.id, "file_path": file_path},
            ) from None
    return SkillFile(path=file_path, content=content)


@router.post(
    "/skills",
    summary="Create a skill",
    status_code=status.HTTP_201_CREATED,
    response_model=SkillDetail,
    responses=api_error_responses(403, 404, 409),
)
async def create_skill(
    request: SkillCreateRequest,
    current_user: CurrentUser,
    http_request: Request,
) -> SkillDetail:
    """Create a custom skill and assign it to ``agent_ids`` atomically: an unknown agent writes nothing."""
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
    if request.name == BRAND_SKILL_NAME:
        # The brand skill row has a deterministic id owned by the brand profile renderer; a tenant row with
        # this name would collide with it on the next render even after the bootstrapped row is gone.
        raise ApiError(
            status.HTTP_409_CONFLICT,
            "skill_name_taken",
            f"Skill '{request.name}' is managed via /brand-profile. Edit the structured profile instead.",
        )
    db = await get_database()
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
            agent_ids=request.agent_ids,
        )
    except AgentsNotFoundError as exc:
        raise ApiError(
            status.HTTP_404_NOT_FOUND,
            "agent_not_found",
            f"Agents not found: {', '.join(exc.agent_ids)}.",
            {"agent_ids": list(exc.agent_ids)},
        ) from exc
    except IntegrityError as exc:
        if sqlstate(exc) != PG_UNIQUE_VIOLATION:
            raise
        raise ApiError(status.HTTP_409_CONFLICT, "skill_name_taken", f"Skill '{request.name}' already exists.") from exc
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    if request.agent_ids:
        await invalidate_tenant_runtime_caches(tools=True, operation="skill creation")
    response = await _written_skill_detail(db, UUID(row["id"]), current_user=current_user)
    await _record_skill_audit(current_user, action="skill.create", skill_id=response.id, before=None, after=response)
    return response


@router.patch(
    "/skills/{skill_id}",
    summary="Update a skill",
    response_model=SkillDetail,
    responses=api_error_responses(403, 404, 409),
)
async def update_skill(request: SkillUpdateRequest, skill_id: SkillIdPath, current_user: CurrentUser) -> SkillDetail:
    """Atomically update a skill's definition, files, and catalog availability, converging consumers' tools."""
    await _require_skill_write(current_user)
    db = await get_database()
    skill = await _require_any_skill(db, skill_id)
    if request.changes_definition:
        _guard_editable_definition(skill)
    if request.expected_revision is not None and skill.revision != request.expected_revision:
        raise _revision_conflict(skill.revision)
    before = await _skill_detail_for_writer(db, skill, current_user=current_user)
    updated = await db.update_db_skill(
        skill.id,
        description=request.description,
        body=request.body,
        tags=request.tags,
        required_tools=request.required_tools,
        frontmatter=request.frontmatter,
        upsert_files=request.files,
        delete_file_paths=request.delete_files,
        available=request.available,
        expected_revision=request.expected_revision,
    )
    if updated is None:
        current = await get_skill_by_id(db, skill_id, include_unavailable=True, include_body=False)
        if current is None:
            raise _skill_not_found(skill_id)
        raise _revision_conflict(current.revision)
    if request.required_tools is not None or request.available is not None:
        await invalidate_tenant_runtime_caches(tools=True, operation="skill update")
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    response = await _written_skill_detail(db, skill_id, current_user=current_user)
    await _record_skill_audit(current_user, action="skill.update", skill_id=skill.id, before=before, after=response)
    return response


def _revision_conflict(current_revision: int) -> ApiError:
    return ApiError(
        status.HTTP_409_CONFLICT,
        "skill_revision_conflict",
        "The skill changed since it was read; reload it and retry.",
        {"current_revision": current_revision},
    )


@router.delete(
    "/skills/{skill_id}",
    summary="Delete a skill",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses=api_error_responses(403, 404, 409),
)
async def delete_skill(skill_id: SkillIdPath, current_user: CurrentUser) -> Response:
    await _require_skill_write(current_user)
    db = await get_database()
    skill = await _require_any_skill(db, skill_id)
    _guard_editable_definition(skill)
    before = await _skill_detail_for_writer(db, skill, current_user=current_user)
    await db.delete_db_skill(skill.id)
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    await invalidate_tenant_runtime_caches(tools=True, operation="skill deletion")
    await _record_skill_audit(current_user, action="skill.delete", skill_id=skill.id, before=before, after=None)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _authorize_assignment_read(current_user: AuthenticatedPrincipal, include_unavailable: bool) -> None:
    if include_unavailable:
        await _require_skill_admin(current_user)


async def _list_agent_skills(
    agent: AgentRef, current_user: AuthenticatedPrincipal, include_unavailable: bool, session: AsyncSession
) -> list[SkillSummary]:
    return await _load_summaries(
        await get_database(),
        current_user=current_user,
        include_files=False,
        agent_id=agent.id,
        include_unavailable=include_unavailable,
        session=session,
    )


def _assignment_conflict(exc: Exception) -> ApiError:
    return ApiError(status.HTTP_409_CONFLICT, "skill_assignment_conflict", str(exc))


async def _assign_skill(agent: AgentRef, skill_id: UUID, current_user: AuthenticatedPrincipal) -> SkillSummary:
    db = await get_database()
    skill = await _require_any_skill(db, skill_id)
    if not skill.is_available_in_catalog:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            "skill_unavailable",
            f"Skill '{skill.name}' is paused in the catalog and cannot be assigned to an agent.",
        )
    try:
        await attach_agent_resource_with_required_tools(db, agent.id, resource_type="skill", resource_id=skill.id)
    except ValueError as exc:
        raise _assignment_conflict(exc) from exc
    await invalidate_agent_resource_runtime_cache(agent.id, tools=True, operation="skill assignment")
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    agents_by_skill = visible_agent_associations(await db.get_agent_refs_by_skill([skill.id]), principal=current_user)
    return SkillSummary(
        **_summary_values(
            skill,
            agents=agents_by_skill[skill.id],
            current_user=current_user,
            can_edit_custom_skills=True,
            default_skill_ids=frozenset(default_skill_ids_for_new_agents()),
        )
    )


async def _unassign_skill(agent: AgentRef, skill_id: UUID, current_user: AuthenticatedPrincipal) -> None:
    db = await get_database()
    skill = await _require_any_skill(db, skill_id)
    try:
        removed = await db.unassign_skill(agent.id, skill.id)
    except RequiredResourceError as exc:
        raise _assignment_conflict(exc) from exc
    if removed:
        await invalidate_agent_resource_runtime_cache(agent.id, tools=False, operation="skill unassignment")
        invalidate_tenant_prompt_block_cache(current_user.tenant_name)


router.include_router(
    agent_assignment_router(
        AgentAssignmentSpec(
            segment="skills",
            id_param="skill_id",
            id_type=UUID,
            response_model=SkillSummary,
            authorize_read=_authorize_assignment_read,
            authorize_write=_require_skill_write,
            list_assigned=_list_agent_skills,
            assign=_assign_skill,
            unassign=_unassign_skill,
        )
    )
)
