"""
Skills API Endpoints.

Exposes the skills catalog (``skills`` + ``skill_files`` tables): list, detail, support files, upload preview,
create, partial update (including catalog availability), and delete. Agent assignment
(``/agents/{agent_id}/skills``) is built by ``agent_assignment_router``. Errors are ``ApiError`` bodies.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Request, Response, status
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StrictBool,
    StrictStr,
    ValidationError,
    model_validator,
)

from agentflow_core.agent_catalog.access import visible_agent_associations
from agentflow_core.agent_tool_requirements import (
    RequiredResourceError,
    ToolGrantChanges,
    preview_skill_tool_grants,
)
from agentflow_core.agents.new_agent_template import new_agent_default_skill_ids
from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.authorization import authorize, resource_author, resource_writer
from agentflow_core.app.endpoints.agent_assignment_routes import AgentAssignmentSpec, AgentIds, agent_assignment_router
from agentflow_core.app.endpoints.catalog_scope import (
    cached_catalog_scope_selection,
    catalog_write_error_boundary,
    get_catalog_principal,
)
from agentflow_core.app.endpoints.control_plane_permissions import has_skill_scope_for_machine
from agentflow_core.app.endpoints.resource_models import CatalogResourceBase, ResourceAgentRef
from agentflow_core.app.endpoints.scope_selection import resolve_admin_scope_selection
from agentflow_core.app.endpoints.shared import (
    REQUEST_ID_LIST_MAX_ITEMS,
    invalidate_agent_resource_runtime_cache,
    invalidate_tenant_runtime_caches,
)
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.app.scope_headers import selected_scope_headers_present
from agentflow_core.artifacts.json_contract import canonical_json_hash
from agentflow_core.audit.catalog_audit_service import record_catalog_mutation
from agentflow_core.catalog_authoring.agent_catalog_store import (
    AgentCatalogStore,
    attach_agent_resource_with_required_tools,
)
from agentflow_core.catalog_authoring.catalog_draft_service import (
    CatalogDraftAlreadyFinalized,
    assign_saved_catalog_draft,
    lock_catalog_draft,
    mark_catalog_draft_created,
    require_catalog_draft,
)
from agentflow_core.catalog_authoring.content_catalog_store import ContentCatalogStore
from agentflow_core.catalog_scope_policy import can_manage_catalog_owner, can_read_catalog_owner
from agentflow_core.database._sqlstate import PG_UNIQUE_VIOLATION, sqlstate
from agentflow_core.database.agent_assignment_store import AgentAssignmentStore
from agentflow_core.database.base import AgentRef
from agentflow_core.database.connection import get_database
from agentflow_core.database.definition_versions import (
    list_definition_versions,
    read_definition_document,
    set_read_only_snapshot,
    use_repeatable_read,
)
from agentflow_core.database.errors import AgentsNotFoundError, ConstraintViolation
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.database.session import DbSession
from agentflow_core.domain_errors import CatalogDraftError
from agentflow_core.error_codes import ErrorCode
from agentflow_core.first_party.brand.brand_profile_service import is_managed_brand_skill
from agentflow_core.identity.authorization import principal_can_administer_agent_resources
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.prompts.block_registry import invalidate_tenant_prompt_block_cache
from agentflow_core.skills import (
    Skill,
    SkillFileEntry,
    get_skill_by_id,
    get_skill_file_content,
    list_skill_file_contents,
    list_skill_file_entries,
    list_skills,
)
from agentflow_core.skills.content_review import SkillReviewFlag, skill_review_flags
from agentflow_core.skills.draft import SkillDraftContent, parse_skill_import
from agentflow_core.skills.validation import (
    MAX_SKILL_BODY_LENGTH,
    SkillDeleteFilePaths,
    SkillDescription,
    SkillFiles,
    SkillFrontmatter,
    SkillName,
    SkillRequiredArtifacts,
    SkillRequiredSkills,
    SkillRequiredTools,
    SkillTags,
    SkillUploadPath,
    validate_skill_file_path,
    validate_skill_not_self_required,
)
from agentflow_core.utils.db_session import session_scope, write_scope

router = APIRouter(
    tags=["skills"], dependencies=[Depends(catalog_write_error_boundary), Depends(get_catalog_principal)]
)

_SKILL_ADMIN_MESSAGE = "Tenant admin permission required for skill changes."
_SKILL_ASSIGNMENT_MESSAGE = "A signed-in user is required to change an agent's skills."
SKILL_ASSIGNMENT_WRITE_GATE = authorize(
    resource_author("skills:write", "skills:admin", "skills:*"), detail=_SKILL_ASSIGNMENT_MESSAGE
)

CurrentUser = Annotated[AuthenticatedPrincipal, Depends(get_current_user)]
# Skill definition writes: an agent-resource admin; a machine token also needs skills:write or a skills admin scope.
SKILL_WRITE_GATE = authorize(resource_writer("skills:write", "skills:admin", "skills:*"), detail=_SKILL_ADMIN_MESSAGE)
SkillWriter = Annotated[AuthenticatedPrincipal, SKILL_WRITE_GATE]
SkillIdPath = Annotated[UUID, Path(description="The skill id")]
SkillFilePath = Annotated[
    str, Path(description="Relative path of a support file"), AfterValidator(validate_skill_file_path)
]


class SkillCreateRequest(SkillDraftContent):
    """A skill draft plus the agents to assign it to in the same transaction."""

    agent_ids: AgentIds = Field(default_factory=list, max_length=REQUEST_ID_LIST_MAX_ITEMS)


class SkillUpdateRequest(BaseModel):
    """Partial update. System and managed skills accept only ``available``."""

    model_config = ConfigDict(extra="forbid")

    description: SkillDescription | None = None
    body: str | None = Field(default=None, max_length=MAX_SKILL_BODY_LENGTH)
    tags: SkillTags | None = None
    required_tools: SkillRequiredTools | None = None
    required_artifacts: SkillRequiredArtifacts | None = None
    required_skills: SkillRequiredSkills | None = None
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
            or self.changes_requirements
            or self.frontmatter is not None
            or bool(self.files)
            or bool(self.delete_files)
        )

    @property
    def changes_requirements(self) -> bool:
        """Whether the update replaces any of the skill's requirement lists."""
        return (
            self.required_tools is not None or self.required_artifacts is not None or self.required_skills is not None
        )


class SkillUploadPreviewRequest(BaseModel):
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


def _permission_denied() -> ApiError:
    return ApiError(status.HTTP_403_FORBIDDEN, ErrorCode.SKILL_ADMIN_REQUIRED, _SKILL_ADMIN_MESSAGE)


async def _require_skill_admin(current_user: AuthenticatedPrincipal) -> None:
    if not principal_can_administer_agent_resources(current_user):
        raise _permission_denied()


async def _can_write_skills(current_user: AuthenticatedPrincipal) -> bool:
    """Whether the caller may change skill definitions, catalog availability, and agent assignments."""
    return principal_can_administer_agent_resources(current_user) and has_skill_scope_for_machine(
        current_user, "skills:write"
    )


async def _require_skill_write(current_user: AuthenticatedPrincipal) -> None:
    if not await _can_write_skills(current_user):
        raise _permission_denied()


def _skill_not_found(skill_id: UUID | str) -> ApiError:
    return ApiError(
        status.HTTP_404_NOT_FOUND,
        ErrorCode.SKILL_NOT_FOUND,
        f"Skill '{skill_id}' not found.",
        {"skill_id": str(skill_id)},
    )


async def _require_visible_skill(
    db: PostgreSQLSessionPool,
    skill_id: UUID,
    *,
    current_user: AuthenticatedPrincipal,
    include_body: bool,
    session: DbSession,
) -> Skill:
    """A skill the caller may read: unavailable skills are visible to skill admins only."""
    skill = await get_skill_by_id(db, skill_id, include_unavailable=True, include_body=include_body, session=session)
    if skill is None or (not skill.available and not principal_can_administer_agent_resources(current_user)):
        raise _skill_not_found(skill_id)
    return skill


async def _require_any_skill(db: PostgreSQLSessionPool, skill_id: UUID) -> Skill:
    """A skill for a caller that passed the write gate, available or not."""
    skill = await get_skill_by_id(db, skill_id, include_unavailable=True)
    if skill is None:
        raise _skill_not_found(skill_id)
    return skill


def _is_managed_skill(skill: Skill) -> bool:
    """The brand skill is rendered from the brand profile; direct skill edits would be overwritten."""
    return is_managed_brand_skill(skill.name, is_system_skill=skill.is_system_skill)


def _guard_editable_definition(skill: Skill) -> None:
    if _is_managed_skill(skill):
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.SKILL_NOT_EDITABLE,
            f"Skill '{skill.name}' is managed via /brand-profile. Edit the structured profile instead.",
        )
    if skill.is_system_skill:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.SKILL_NOT_EDITABLE,
            f"Skill '{skill.name}' is a system skill; only its availability can change.",
        )
    if not can_manage_catalog_owner(skill.owner_scope):
        raise ApiError(
            status.HTTP_403_FORBIDDEN,
            ErrorCode.SKILL_SCOPE_MISMATCH,
            "Skill definition can only be edited at its creation scope.",
        )


def _summary_values(
    skill: Skill, *, agents: list[AgentRef], can_write: bool, default_skill_ids: frozenset[str]
) -> dict[str, Any]:
    """The ``SkillSummary`` fields of one skill, without ``files``; ``can_write`` is ``_can_write_skills``."""
    return {
        "id": skill.id,
        "name": skill.name,
        "description": skill.description,
        "source": "system" if skill.is_system_skill else "custom",
        "available": skill.available,
        "editable": (
            can_write
            and not skill.is_system_skill
            and not _is_managed_skill(skill)
            and can_manage_catalog_owner(skill.owner_scope)
        ),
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


# Skills are a tenant configuration catalog; the cap bounds the response, not today's catalogs.
SKILL_LIST_LIMIT = 200


async def _load_summaries(
    db: PostgreSQLSessionPool,
    *,
    current_user: AuthenticatedPrincipal,
    include_files: bool,
    agent_id: str | None = None,
    include_unavailable: bool,
    name: str | None = None,
    limit: int | None = None,
    session: DbSession | None = None,
) -> list[SkillSummary]:
    """Catalog or agent-assigned summaries with their agents (and support files), in one session; at most ``limit``."""
    async with session_scope(db, session) as session:
        skills = await list_skills(
            db=db,
            agent_id=agent_id,
            include_unavailable=include_unavailable,
            names=None if name is None else [name],
            session=session,
        )
        if limit is not None:
            # Capped after the owner-scope read filter, before the per-skill agent and file reads.
            skills = skills[:limit]
        skill_ids = [skill.id for skill in skills]
        agents_by_skill = visible_agent_associations(
            await AgentAssignmentStore(db).get_agent_refs_by_skill(skill_ids, session=session), principal=current_user
        )
        file_entries_by_skill = await list_skill_file_entries(db, skill_ids, session=session) if include_files else None
    can_write = await _can_write_skills(current_user)
    default_skill_ids = new_agent_default_skill_ids()
    summaries: list[SkillSummary] = []
    for skill in skills:
        values = _summary_values(
            skill, agents=agents_by_skill[skill.id], can_write=can_write, default_skill_ids=default_skill_ids
        )
        if file_entries_by_skill is None:
            summaries.append(SkillSummary(**values))
        else:
            summaries.append(SkillSummary(**values, files=_file_entry_responses(file_entries_by_skill[skill.id])))
    return summaries


async def _load_detail_parts(
    db: PostgreSQLSessionPool, skill: Skill, *, session: DbSession | None = None
) -> tuple[list[AgentRef], list[SkillFileEntry]]:
    """The assigned agents (before visibility filtering) and support-file listing of one skill."""
    agents = (await AgentAssignmentStore(db).get_agent_refs_by_skill([skill.id], session=session))[skill.id]
    return agents, (await list_skill_file_entries(db, [skill.id], session=session))[skill.id]


def _skill_detail_response(
    skill: Skill,
    *,
    agents: list[AgentRef],
    file_entries: list[SkillFileEntry],
    current_user: AuthenticatedPrincipal,
    can_write: bool,
) -> SkillDetail:
    """Detail payload: metadata, full body, frontmatter, support-file listing, and the visible assigned agents."""
    visible_agents = visible_agent_associations({skill.id: agents}, principal=current_user)[skill.id]
    return SkillDetail(
        **_summary_values(
            skill, agents=visible_agents, can_write=can_write, default_skill_ids=new_agent_default_skill_ids()
        ),
        body=skill.require_body(),
        frontmatter=skill.require_frontmatter(),
        files=_file_entry_responses(file_entries),
    )


async def _skill_detail_for_writer(
    db: PostgreSQLSessionPool, skill: Skill, *, current_user: AuthenticatedPrincipal
) -> SkillDetail:
    """Detail for a caller that passed ``_require_skill_write``."""
    agents, file_entries = await _load_detail_parts(db, skill)
    return _skill_detail_response(
        skill, agents=agents, file_entries=file_entries, current_user=current_user, can_write=True
    )


async def _written_skill_detail(
    db: PostgreSQLSessionPool, skill_id: UUID, *, current_user: AuthenticatedPrincipal
) -> SkillDetail:
    """Detail of a skill the caller just wrote."""
    skill = await get_skill_by_id(db, skill_id, include_unavailable=True)
    if skill is None:
        raise RuntimeError(f"Skill '{skill_id}' disappeared after a committed write")
    return await _skill_detail_for_writer(db, skill, current_user=current_user)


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
    include_unavailable: Annotated[bool, Query(description="Include unavailable skills")] = False,
    name: Annotated[SkillName | None, Query(description="Only the skill with this exact name")] = None,
    limit: Annotated[int, Query(ge=1, le=SKILL_LIST_LIMIT, description="Most skills to return, by name")] = (
        SKILL_LIST_LIMIT
    ),
) -> list[SkillSummary]:
    if include_unavailable:
        await _require_skill_admin(current_user)
    return await _load_summaries(
        await get_database(),
        current_user=current_user,
        include_files=include_files,
        include_unavailable=include_unavailable,
        name=name,
        limit=limit,
    )


@router.post("/skills/review", summary="Review authored skill text", responses=api_error_responses(403))
async def review_skill(request: SkillDraftContent, current_user: SkillWriter) -> list[SkillReviewFlag]:
    return skill_review_flags((request.description, request.body, *request.files.values()))


@router.post(
    "/skills/preview",
    summary="Parse a skill upload without saving it",
    response_model=SkillDraftContent,
    responses=api_error_responses(403),
)
async def preview_skill(request: SkillUploadPreviewRequest, current_user: SkillWriter) -> SkillDraftContent:
    """Parse one uploaded skill directory or Markdown file without persisting it.

    An upload that does not parse returns 422 ``skill_import_invalid``; malformed request bodies keep FastAPI's 422.
    """
    try:
        return parse_skill_import(request.files)
    except ValueError as exc:
        raise ApiError(status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorCode.SKILL_IMPORT_INVALID, str(exc)) from exc


@router.get(
    "/skills/{skill_id}",
    summary="Get a skill",
    response_model=SkillDetail,
    responses=api_error_responses(404),
)
async def get_skill_detail(skill_id: SkillIdPath, current_user: CurrentUser) -> SkillDetail:
    db = await get_database()
    async with session_scope(db, None) as session:
        skill = await _require_visible_skill(
            db, skill_id, current_user=current_user, include_body=True, session=session
        )
        agents, file_entries = await _load_detail_parts(db, skill, session=session)
    return _skill_detail_response(
        skill,
        agents=agents,
        file_entries=file_entries,
        current_user=current_user,
        can_write=await _can_write_skills(current_user),
    )


@router.get(
    "/skills/{skill_id}/export",
    summary="Export a portable skill definition and its support files",
    response_model=SkillDraftContent,
    responses=api_error_responses(404),
)
async def export_skill(skill_id: SkillIdPath, current_user: CurrentUser) -> SkillDraftContent:
    """Return a document accepted by skill creation, without tenant grants or owner identity."""
    include_unavailable = principal_can_administer_agent_resources(current_user)
    db = await get_database()
    async with session_scope(db, None) as session:
        # Export definition and file bodies from one revision, even during a concurrent edit.
        await use_repeatable_read(session)
        document, _ = await _read_skill_document(db, skill_id, include_unavailable, session)
    return document


async def _read_skill_document(
    db: PostgreSQLSessionPool, skill_id: UUID, include_unavailable: bool, session: DbSession
) -> tuple[SkillDraftContent, int]:
    skill = await get_skill_by_id(db, skill_id, include_unavailable=include_unavailable, session=session)
    if skill is None:
        raise _skill_not_found(skill_id)
    files = await list_skill_file_contents(db, skill.id, session=session)
    document = SkillDraftContent(
        name=skill.name,
        description=skill.description,
        body=skill.require_body(),
        frontmatter=skill.require_frontmatter(),
        tags=list(skill.tags),
        required_tools=sorted(skill.required_tools),
        required_artifacts=sorted(skill.required_artifacts),
        required_skills=sorted(skill.required_skills),
        files=dict(files),
    )
    return document, skill.revision


class SkillVersionSummary(BaseModel):
    revision: int
    superseded_at: datetime
    superseded_by_user_id: str | None


class RestoreSkillVersionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(strict=True, ge=1)


SkillVersionPath = Annotated[int, Path(ge=1)]


async def _require_skill_history_access(
    db: PostgreSQLSessionPool, skill_id: UUID, principal: AuthenticatedPrincipal
) -> None:
    await _require_skill_write(principal)
    _guard_editable_definition(await _require_any_skill(db, skill_id))


@router.get("/skills/{skill_id}/versions", responses=api_error_responses(403, 404, 409))
async def list_skill_versions(
    skill_id: SkillIdPath,
    current_user: CurrentUser,
    before_revision: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
) -> list[SkillVersionSummary]:
    db = await get_database()
    await _require_skill_history_access(db, skill_id, current_user)
    async with session_scope(db, None) as session:
        rows = await list_definition_versions(session, "skill", skill_id, before_revision=before_revision, limit=limit)
        return [SkillVersionSummary.model_validate(row) for row in rows]


@router.get("/skills/{skill_id}/versions/{revision}", responses=api_error_responses(403, 404, 409))
async def get_skill_version(
    skill_id: SkillIdPath, revision: SkillVersionPath, current_user: CurrentUser
) -> SkillDraftContent:
    db = await get_database()
    await _require_skill_history_access(db, skill_id, current_user)
    async with session_scope(db, None) as session:
        document = await read_definition_document(session, "skill", skill_id, revision)
    if document is None:
        raise ApiError(404, ErrorCode.SKILL_VERSION_NOT_FOUND, f"No stored definition for skill revision {revision}.")
    return SkillDraftContent.model_validate(document)


class SkillDefinitionChange(BaseModel):
    field: str
    file_path: str | None = None
    current: JsonValue
    previous: JsonValue


class SkillVersionComparison(BaseModel):
    current_revision: int
    changes: list[SkillDefinitionChange]


@router.get("/skills/{skill_id}/versions/{revision}/comparison", responses=api_error_responses(403, 404, 409))
async def compare_skill_version(
    skill_id: SkillIdPath, revision: SkillVersionPath, current_user: CurrentUser
) -> SkillVersionComparison:
    previous = await get_skill_version(skill_id, revision, current_user)
    db = await get_database()
    async with session_scope(db, None) as session:
        await use_repeatable_read(session)
        current, current_revision = await _read_skill_document(db, skill_id, True, session)
    changes = []
    for field in SkillDraftContent.model_fields:
        if field == "files":
            for path in sorted(previous.files.keys() | current.files.keys()):
                before, now = previous.files.get(path), current.files.get(path)
                if before != now:
                    changes.append(SkillDefinitionChange(field=field, file_path=path, current=now, previous=before))
        else:
            before, now = getattr(previous, field), getattr(current, field)
            if field in {"required_tools", "required_skills", "required_artifacts"}:
                before, now = sorted(before), sorted(now)
            if before != now:
                changes.append(SkillDefinitionChange(field=field, current=now, previous=before))
    return SkillVersionComparison(current_revision=current_revision, changes=changes)


@router.post("/skills/{skill_id}/versions/{revision}/restore", responses=api_error_responses(403, 404, 409, 422))
async def restore_skill_version(
    skill_id: SkillIdPath, revision: SkillVersionPath, request: RestoreSkillVersionRequest, current_user: SkillWriter
) -> SkillDetail:
    document = await get_skill_version(skill_id, revision, current_user)
    patch = SkillUpdateRequest.model_validate(
        {
            **document.model_dump(exclude={"name"}),
            "expected_revision": request.expected_revision,
        }
    )
    return await _update_skill(patch, skill_id, current_user, restored_from_revision=revision)


@router.get(
    "/skills/{skill_id}/files/{file_path:path}",
    summary="Get one support file of a skill",
    response_model=SkillFile,
    responses=api_error_responses(404),
)
async def get_skill_file(skill_id: SkillIdPath, file_path: SkillFilePath, current_user: CurrentUser) -> SkillFile:
    db = await get_database()
    async with session_scope(db, None) as session:
        skill = await _require_visible_skill(
            db, skill_id, current_user=current_user, include_body=False, session=session
        )
        content = await get_skill_file_content(db, skill.id, file_path, session=session)
    if content is None:
        raise ApiError(
            status.HTTP_404_NOT_FOUND,
            ErrorCode.SKILL_FILE_NOT_FOUND,
            f"File '{file_path}' not found for skill '{skill.name}'",
            {"skill_id": skill.id, "file_path": file_path},
        )
    return SkillFile(path=file_path, content=content)


@router.post(
    "/skills",
    summary="Create a skill",
    status_code=status.HTTP_201_CREATED,
    response_model=SkillDetail,
    responses=api_error_responses(403, 404, 409, 422, 503),
)
async def create_skill(
    request: SkillCreateRequest,
    current_user: SkillWriter,
    http_request: Request,
) -> SkillDetail:
    return await _create_skill(request, current_user, http_request)


class SkillFromDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    draft_id: str = Field(min_length=1, max_length=255)
    expected_content_hash: StrictStr = Field(pattern=r"^[a-f0-9]{64}$")
    agent_ids: AgentIds = Field(default_factory=list, max_length=REQUEST_ID_LIST_MAX_ITEMS)


@router.post(
    "/skills/from-draft",
    response_model=SkillDetail,
    status_code=201,
    responses=api_error_responses(403, 404, 409, 422, 503),
)
async def create_skill_from_draft(
    request: SkillFromDraftRequest,
    current_user: SkillWriter,
    http_request: Request,
) -> SkillDetail:
    try:
        draft = await require_catalog_draft(request.draft_id, "skill", current_user.user_id)
        if not draft.state.get("created") and canonical_json_hash(draft.content) != request.expected_content_hash:
            raise CatalogDraftError("The draft changed during review. Reload it and review again.")
        db = await get_database()
        saved_id = await assign_saved_catalog_draft(
            request.draft_id, "skill", draft.content, request.agent_ids, current_user
        )
        if saved_id is not None:
            await invalidate_tenant_runtime_caches(tools=True, operation="skill draft assignment")
            return await _written_skill_detail(db, UUID(saved_id), current_user=current_user)
        definition = SkillCreateRequest.model_validate({**draft.content, "agent_ids": request.agent_ids})
        return await _create_skill(
            definition, current_user, http_request, draft_id=request.draft_id, draft_content=draft.content
        )
    except AgentsNotFoundError as exc:
        raise ApiError(
            404, ErrorCode.AGENT_NOT_FOUND, "Selected agent does not exist.", {"agent_ids": list(exc.agent_ids)}
        ) from exc
    except CatalogDraftError as exc:
        raise ApiError(409, ErrorCode.CATALOG_DRAFT_CONFLICT, str(exc)) from exc
    except ValidationError as exc:
        raise ApiError(409, ErrorCode.SKILL_DRAFT_INVALID, "The persisted skill draft is invalid.") from exc


async def _create_skill(
    request: SkillCreateRequest,
    current_user: CurrentUser,
    http_request: Request,
    *,
    draft_id: str | None = None,
    draft_content: dict[str, Any] | None = None,
) -> SkillDetail:
    """Create a custom skill and assign it to ``agent_ids`` atomically: an unknown agent writes nothing.

    Callers are routes gated by ``SkillWriter``.
    """
    selection = cached_catalog_scope_selection(http_request, current_user)
    if selection is None and selected_scope_headers_present(http_request):
        selection = await resolve_admin_scope_selection(http_request, current_user, scope_label="Skill creation")
    creation_scope_path = tuple(segment.ref for segment in selection[1].segments) if selection is not None else ()
    if is_managed_brand_skill(request.name, is_system_skill=True):
        # The brand skill row has a deterministic id owned by the brand profile renderer; a tenant row with
        # this name would collide with it on the next render even after the bootstrapped row is gone.
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.SKILL_NAME_TAKEN,
            f"Skill '{request.name}' is managed via /brand-profile. Edit the structured profile instead.",
        )
    db = await get_database()
    try:
        async with write_scope(db, None) as session:
            draft = None
            if draft_id is not None:
                if draft_content is None:
                    raise ValueError("A draft finalization requires its persisted content")
                draft = await lock_catalog_draft(session, draft_id, "skill", draft_content)
                if draft.state.get("created"):
                    # A concurrent retry finalized it while this one waited on the draft lock; read it after
                    # the session closes (QRY-2).
                    raise CatalogDraftAlreadyFinalized(draft.state["skill_id"])
            ToolGrantChanges.track(session)
            row = await ContentCatalogStore(db).create_db_skill(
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
                session=session,
            )
            if draft is not None:
                await mark_catalog_draft_created(session, draft, "skill", row["id"], assigned=bool(request.agent_ids))
            await record_catalog_mutation(
                session,
                current_user,
                action="skill.create",
                kind="skill",
                resource_id=row["id"],
                before=None,
                after=request.model_dump(mode="json"),
                skill_text_flags=skill_review_flags((request.description, request.body, *request.files.values())),
                origin_draft=draft,
            )
    except CatalogDraftAlreadyFinalized as finalized:
        return await _written_skill_detail(db, UUID(finalized.resource_id), current_user=current_user)
    except AgentsNotFoundError as exc:
        raise ApiError(
            status.HTTP_404_NOT_FOUND,
            ErrorCode.AGENT_NOT_FOUND,
            f"Agents not found: {', '.join(exc.agent_ids)}.",
            {"agent_ids": list(exc.agent_ids)},
        ) from exc
    except ConstraintViolation as exc:
        if sqlstate(exc) != PG_UNIQUE_VIOLATION:
            raise
        raise ApiError(
            status.HTTP_409_CONFLICT, ErrorCode.SKILL_NAME_TAKEN, f"Skill '{request.name}' already exists."
        ) from exc
    if request.agent_ids:
        await invalidate_tenant_runtime_caches(tools=True, operation="skill creation")
    elif broadcast := invalidate_tenant_prompt_block_cache(current_user.tenant_name):
        await broadcast
    response = await _written_skill_detail(db, UUID(row["id"]), current_user=current_user)
    return response


class SkillToolGrantPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    required_tools: SkillRequiredTools
    expected_revision: int = Field(strict=True, ge=1)


class SkillAgentToolGrant(BaseModel):
    agent_id: str
    agent_name: str
    added_tools: list[str]


@router.post(
    "/skills/{skill_id}/tool-grants/preview",
    summary="Preview tool grants for a proposed skill edit",
    responses=api_error_responses(403, 404, 409),
)
async def preview_skill_grants(
    request: SkillToolGrantPreviewRequest, skill_id: SkillIdPath, current_user: SkillWriter
) -> list[SkillAgentToolGrant]:
    db = await get_database()
    async with session_scope(db, None) as session:
        await set_read_only_snapshot(session)
        skill = await get_skill_by_id(db, skill_id, include_unavailable=True, include_body=False, session=session)
        if skill is None:
            raise _skill_not_found(skill_id)
        _guard_editable_definition(skill)
        if request.expected_revision != skill.revision:
            raise _revision_conflict(skill.revision)
        grants = await preview_skill_tool_grants(session, skill.name, request.required_tools)
        return [
            SkillAgentToolGrant(agent_id=agent_id, agent_name=name, added_tools=tools)
            for agent_id, name, tools in grants
        ]


@router.patch(
    "/skills/{skill_id}",
    summary="Update a skill",
    response_model=SkillDetail,
    responses=api_error_responses(403, 404, 409),
)
async def update_skill(request: SkillUpdateRequest, skill_id: SkillIdPath, current_user: SkillWriter) -> SkillDetail:
    """Atomically update a skill's definition, files, and catalog availability, converging consumers' tools."""
    return await _update_skill(request, skill_id, current_user)


async def _update_skill(
    request: SkillUpdateRequest,
    skill_id: UUID,
    current_user: AuthenticatedPrincipal,
    *,
    restored_from_revision: int | None = None,
) -> SkillDetail:
    """Callers are routes gated by ``SkillWriter``."""
    db = await get_database()
    skill = await _require_any_skill(db, skill_id)
    if request.changes_definition:
        _guard_editable_definition(skill)
    if request.required_skills is not None:
        try:
            validate_skill_not_self_required(skill.name, request.required_skills)
        except ValueError as exc:
            raise ApiError(status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorCode.SKILL_DEFINITION_INVALID, str(exc)) from exc
    if request.expected_revision is not None and skill.revision != request.expected_revision:
        raise _revision_conflict(skill.revision)
    before = await _skill_detail_for_writer(db, skill, current_user=current_user)
    async with write_scope(db, None) as session:
        ToolGrantChanges.track(session)
        updated = await ContentCatalogStore(db).update_db_skill(
            skill.id,
            description=request.description,
            body=request.body,
            tags=request.tags,
            required_tools=request.required_tools,
            required_artifacts=request.required_artifacts,
            required_skills=request.required_skills,
            frontmatter=request.frontmatter,
            upsert_files=request.files,
            delete_file_paths=(
                [entry.path for entry in before.files if entry.path not in request.files]
                if restored_from_revision is not None and request.files is not None
                else request.delete_files
            ),
            available=request.available,
            expected_revision=request.expected_revision,
            actor_user_id=current_user.user_id,
            session=session,
        )
        if updated is not None:
            await record_catalog_mutation(
                session,
                current_user,
                action="skill.restore" if restored_from_revision is not None else "skill.update",
                restored_from_revision=restored_from_revision,
                kind="skill",
                resource_id=skill.id,
                before=before.model_dump(mode="json"),
                after=updated,
                skill_text_flags=skill_review_flags(
                    (request.description or "", request.body or "", *(request.files or {}).values())
                ),
            )
    if updated is None:
        current = await get_skill_by_id(db, skill_id, include_unavailable=True, include_body=False)
        if current is None:
            raise _skill_not_found(skill_id)
        raise _revision_conflict(current.revision)
    if request.changes_requirements or request.available is not None:
        await invalidate_tenant_runtime_caches(tools=True, operation="skill update")
    elif broadcast := invalidate_tenant_prompt_block_cache(current_user.tenant_name):
        await broadcast
    response = await _written_skill_detail(db, skill_id, current_user=current_user)
    return response


def _revision_conflict(current_revision: int) -> ApiError:
    return ApiError(
        status.HTTP_409_CONFLICT,
        ErrorCode.SKILL_REVISION_CONFLICT,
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
async def delete_skill(skill_id: SkillIdPath, current_user: SkillWriter) -> Response:
    db = await get_database()
    skill = await _require_any_skill(db, skill_id)
    _guard_editable_definition(skill)
    before = await _skill_detail_for_writer(db, skill, current_user=current_user)
    async with write_scope(db, None) as session:
        ToolGrantChanges.track(session)
        await ContentCatalogStore(db).delete_db_skill(skill.id, session=session)
        await record_catalog_mutation(
            session,
            current_user,
            action="skill.delete",
            kind="skill",
            resource_id=skill.id,
            before=before.model_dump(mode="json"),
            after=None,
        )
    await invalidate_tenant_runtime_caches(tools=True, operation="skill deletion")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _authorize_assignment_read(current_user: AuthenticatedPrincipal, include_unavailable: bool) -> None:
    if include_unavailable:
        await _require_skill_admin(current_user)


async def _list_agent_skills(
    agent: AgentRef, current_user: AuthenticatedPrincipal, include_unavailable: bool, session: DbSession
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
    return ApiError(status.HTTP_409_CONFLICT, ErrorCode.SKILL_ASSIGNMENT_CONFLICT, str(exc))


async def _require_assignable_skill(
    db: PostgreSQLSessionPool, skill_id: UUID, current_user: AuthenticatedPrincipal
) -> Skill:
    """A skill the caller can see at its selected catalog scope, available or not."""
    skill = await _require_any_skill(db, skill_id)
    if not can_read_catalog_owner(skill.owner_scope, current_user):
        raise _skill_not_found(skill_id)
    return skill


async def _assign_skill(agent: AgentRef, skill_id: UUID, current_user: AuthenticatedPrincipal) -> SkillSummary:
    db = await get_database()
    skill = await _require_assignable_skill(db, skill_id, current_user)
    if not skill.available:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.SKILL_UNAVAILABLE,
            f"Skill '{skill.name}' is unavailable and cannot be assigned to an agent.",
        )
    try:
        async with write_scope(db, None) as session:
            ToolGrantChanges.track(session)
            await attach_agent_resource_with_required_tools(
                db,
                agent.id,
                resource_type="skill",
                resource_id=skill.id,
                session=session,
            )
            await record_catalog_mutation(
                session,
                current_user,
                action="skill.assign",
                kind="skill",
                resource_id=skill.id,
                before=None,
                after={"name": skill.name, "agent_ids": [agent.id]},
            )
    except ValueError as exc:
        raise _assignment_conflict(exc) from exc
    await invalidate_agent_resource_runtime_cache(agent.id, tools=True, operation="skill assignment")
    agents_by_skill = visible_agent_associations(
        await AgentAssignmentStore(db).get_agent_refs_by_skill([skill.id]), principal=current_user
    )
    return SkillSummary(
        **_summary_values(
            skill,
            agents=agents_by_skill[skill.id],
            can_write=await _can_write_skills(current_user),
            default_skill_ids=new_agent_default_skill_ids(),
        )
    )


async def _unassign_skill(agent: AgentRef, skill_id: UUID, current_user: AuthenticatedPrincipal) -> None:
    db = await get_database()
    skill = await _require_assignable_skill(db, skill_id, current_user)
    try:
        async with write_scope(db, None) as session:
            ToolGrantChanges.track(session)
            removed = await AgentCatalogStore(db).unassign_skill(agent.id, skill.id, session=session)
            if removed:
                await record_catalog_mutation(
                    session,
                    current_user,
                    action="skill.unassign",
                    kind="skill",
                    resource_id=skill.id,
                    before={"name": skill.name, "agent_ids": [agent.id]},
                    after=None,
                )
    except RequiredResourceError as exc:
        raise _assignment_conflict(exc) from exc
    if removed:
        await invalidate_agent_resource_runtime_cache(agent.id, tools=False, operation="skill unassignment")


SKILL_ASSIGNMENTS = AgentAssignmentSpec(
    segment="skills",
    id_param="skill_id",
    id_type=UUID,
    response_model=SkillSummary,
    authorize_read=_authorize_assignment_read,
    write_policy=SKILL_ASSIGNMENT_WRITE_GATE,
    list_assigned=_list_agent_skills,
    assign=_assign_skill,
    unassign=_unassign_skill,
)
router.include_router(agent_assignment_router(SKILL_ASSIGNMENTS))
