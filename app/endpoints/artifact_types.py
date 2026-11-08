"""
Artifact Type API Endpoints (catalog, not instances).

Distinct from ``app/endpoints/artifacts.py`` which exposes operations on
artifact INSTANCES (state, content, actions). This module exposes the
artifact TYPE catalog (the ``artifacts`` table), tenant CRUD, and per-agent
attach/detach via the ``agent_artifacts`` junction. Layout parallels
``app/endpoints/skills.py`` (admin guard, CRUD, agent junction helpers).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
import re
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError
from sqlalchemy.exc import IntegrityError

from app.endpoints.catalog_scope import (
    cached_catalog_scope_selection,
    catalog_write_error_boundary,
    get_catalog_principal,
)
from app.endpoints.control_plane_permissions import require_artifact_scope_for_machine
from app.endpoints.principal_guards import require_tenant_admin_principal
from app.endpoints.scope_selection import principal_with_verified_scope, resolve_admin_scope_selection
from app.endpoints.shared import (
    MessageResponse,
    _resolve_agent_db_id,
    attach_agent_resource_with_required_tools,
    detach_agent_resource,
    get_agent_by_id,
    invalidate_tenant_runtime_caches,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from app.scope_headers import selected_scope_headers_present
from framework.artifacts import (
    Artifact,
    get_all_schemas,
    get_artifact,
    get_event_actions,
    list_artifacts,
)
from framework.artifacts.action_metadata import resolve_artifact_action_surface
from framework.artifacts.catalog import list_artifact_summaries
from framework.artifacts.custom_renderer import (
    CUSTOM_ARTIFACT_DRAFT_TYPE,
    CustomArtifactAuthoringContext,
    CustomArtifactDefinition,
)
from framework.artifacts.defaults import (
    default_artifact_ids_for_new_agents,
    get_artifact_runtime_config,
    is_llm_authored_artifact_type,
)
from framework.artifacts.legacy_custom_renderer import (
    LegacyCustomArtifactDefinition,
    build_legacy_custom_artifact_teaching_prompt,
)
from framework.artifacts.manifest import artifact_manifests
from framework.artifacts.specs import MAX_ARTIFACT_SPEC_BODY_CHARS, artifact_spec_body_problem
from framework.database._sqlstate import PG_UNIQUE_VIOLATION, sqlstate
from framework.database.base import ArtifactReviewMarkerProjection
from framework.database.connection import get_database
from framework.execution.runtime_partition import (
    bound_scope_partition,
    current_runtime_scope_partition,
    selected_scope_partition,
)
from framework.extensions.catalog_exposure import is_artifact_exposed_in_catalog
from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache
from framework.services.access_control_service import require_conversation_access
from framework.services.agent_catalog_service import agent_metadata_read_session, get_active_agent_catalog_entry
from framework.services.agent_tool_requirements import read_skill_dependency_graph
from framework.services.artifact_review_markers import artifact_review_marker_projection
from framework.services.artifact_service import ARTIFACT_WRITE_ACCESS_LEVEL, INTERNAL_ARTIFACT_TYPES
from framework.services.catalog_agent_associations import visible_agent_associations
from framework.services.catalog_scope_policy import can_manage_catalog_owner, selected_catalog_scope
from framework.services.custom_artifact_service import (
    CustomArtifactDraftAuthoringDetailsError,
    CustomArtifactDraftInvalidError,
    CustomArtifactDraftNotFoundError,
    build_custom_artifact_mdx_teaching_prompt,
    finalize_custom_artifact_draft,
)
from framework.services.resource_dependencies import ResourceGraph, required_resource_names
from framework.streaming.artifact_parsers import invalidate_tenant_artifact_type_cache
from framework.tools.catalog import ARTIFACT_LOADER_TOOL_NAME


def _invalidate_artifact_catalog_caches(tenant_name: str) -> None:
    """Invalidate both the streaming-type parser cache and the tenant's
    prompt block cache.

    The streaming cache (``invalidate_tenant_artifact_type_cache``) keeps the
    artifact parser state fresh; the prompt block cache drives the
    ``<available_artifacts>`` catalog the LLM sees. Mutations to tenant
    artifact types must bust both across every user in the tenant (not just
    the caller) to avoid stale catalog state.
    """
    invalidate_tenant_artifact_type_cache(tenant_name)
    invalidate_tenant_prompt_block_cache(tenant_name)


router = APIRouter(
    tags=["artifact-types"], dependencies=[Depends(catalog_write_error_boundary), Depends(get_catalog_principal)]
)
_DEFAULT_NEW_AGENT_ARTIFACT_IDS = frozenset(default_artifact_ids_for_new_agents())


async def _require_artifact_type_admin(current_user: AuthenticatedPrincipal) -> None:
    if getattr(current_user, "token_use", None) == "runtime_session":
        raise HTTPException(status_code=403, detail="Tenant admin permission required for artifact type changes.")
    await require_tenant_admin_principal(
        current_user, detail="Tenant admin permission required for artifact type changes."
    )


async def _require_artifact_type_write(current_user: AuthenticatedPrincipal) -> None:
    await _require_artifact_type_admin(current_user)
    require_artifact_scope_for_machine(current_user, "artifacts:write")


# Snake-case (not kebab like skills): artifact names double as XML tag
# names the LLM emits (<my_type>...</my_type>) and as keys for the Python
# summarizer registry (_SUMMARIZERS["my_type"]). Underscores keep both
# uses clean; hyphens would force tag quoting and block Python identifier
# pairing.
_ARTIFACT_NAME_PATTERN = r"^[a-z_][a-z0-9_]*$"
_ACTION_NAME_PATTERN = r"^[a-z0-9_]+$"
ArtifactDisplayMode = Literal["panel", "inline"]


def _is_custom_artifact(spec: Artifact) -> bool:
    return bool(spec.created_by_user_id)


def _guard_editable_artifact(spec: Artifact) -> None:
    if not _is_custom_artifact(spec):
        raise HTTPException(
            status_code=409,
            detail=f"Artifact type '{spec.name}' is system-managed and cannot be edited from settings.",
        )
    if not can_manage_catalog_owner(spec.owner_scope):
        raise HTTPException(status_code=403, detail="Artifact definition can only be edited at its creation scope.")


def _require_catalog_exposed_artifact(spec: Artifact, identifier: str) -> None:
    if not is_artifact_exposed_in_catalog(spec.name):
        raise HTTPException(status_code=404, detail=f"Artifact type '{identifier}' not found")


def _require_loadable_spec_body(body: str) -> None:
    problem = artifact_spec_body_problem(body)
    if problem is not None:
        raise HTTPException(status_code=422, detail=f"Artifact type teaching body {problem}.")


class ArtifactTypeCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64, pattern=_ARTIFACT_NAME_PATTERN)
    description: str = Field(min_length=1, max_length=1024, pattern=r"\S")
    # The tag contract load_artifact_spec serves whole; required unless an MDX definition generates it.
    body: str | None = Field(default=None, min_length=1, max_length=MAX_ARTIFACT_SPEC_BODY_CHARS, pattern=r"\S")
    label: str = Field(min_length=1, max_length=255, pattern=r"\S")
    icon: str = Field(default="sparkles", min_length=1, max_length=100)
    default_status: str = Field(default="Draft", min_length=1, max_length=64)
    in_progress_status: str = Field(default="", max_length=64)
    actions: dict[str, str | None] = Field(default_factory=dict)
    requires_review: bool = False
    review_resolves_on: list[str] = Field(default_factory=list)
    supports_streaming: bool = True
    display_mode: ArtifactDisplayMode = "panel"
    summarizer_name: str | None = Field(default=None, max_length=64)
    mdx_source: str | None = Field(default=None, min_length=1, max_length=65536)
    example_data: dict[str, JsonValue] | None = None


class ArtifactTypeUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: str | None = Field(default=None, min_length=1, max_length=1024, pattern=r"\S")
    body: str | None = Field(default=None, min_length=1, max_length=MAX_ARTIFACT_SPEC_BODY_CHARS, pattern=r"\S")
    label: str | None = Field(default=None, min_length=1, max_length=255, pattern=r"\S")
    icon: str | None = Field(default=None, min_length=1, max_length=100)
    default_status: str | None = Field(default=None, min_length=1, max_length=64)
    in_progress_status: str | None = Field(default=None, max_length=64)
    actions: dict[str, str | None] | None = None
    requires_review: bool | None = None
    review_resolves_on: list[str] | None = None
    supports_streaming: bool | None = None
    display_mode: ArtifactDisplayMode | None = None
    summarizer_name: str | None = Field(default=None, max_length=64)
    mdx_source: str | None = Field(default=None, min_length=1, max_length=65536)
    example_data: dict[str, JsonValue] | None = None


class ArtifactTypeAvailabilityUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    available: bool = Field(strict=True)


def _spec_to_dict(
    spec: Artifact, *, agents: list[str], resource_graph: ResourceGraph, include_body: bool = False
) -> dict:
    runtime_config = get_artifact_runtime_config(spec.name, supports_streaming=spec.supports_streaming)
    action_surface = resolve_artifact_action_surface(spec.name, spec.actions)
    custom = _is_custom_artifact(spec)
    result = {
        "id": spec.id,
        "name": spec.name,
        "description": spec.description,
        "label": spec.label,
        "icon": spec.icon,
        "default_status": spec.default_status,
        "in_progress_status": spec.in_progress_status,
        "actions": dict(spec.actions),
        "action_names": list(action_surface.action_names),
        "action_metadata": action_surface.action_metadata,
        "state_actions": action_surface.state_actions,
        "event_actions": list(action_surface.event_actions),
        "backend_actions": list(action_surface.backend_actions),
        "requires_review": spec.requires_review,
        "review_resolves_on": list(spec.review_resolves_on),
        "supports_streaming": spec.supports_streaming,
        "display_mode": spec.display_mode,
        "auto_open": runtime_config["auto_open"],
        "stream_progress": runtime_config["stream_progress"],
        "stream_result": runtime_config["stream_result"],
        "summarizer_name": spec.summarizer_name,
        "has_custom_renderer": spec.render_spec is not None or bool(spec.mdx_source),
        "render_spec": spec.render_spec,
        "example_content": spec.example_content,
        "mdx_source": spec.mdx_source,
        "example_data": spec.example_data,
        "available": spec.available,
        "archived": not spec.is_active,
        "origin": "user" if custom else "system",
        "editable": custom and can_manage_catalog_owner(spec.owner_scope),
        "owner_scope": spec.owner_scope.model_dump() if spec.owner_scope is not None else None,
        "managed": False,
        "created_by_user_id": spec.created_by_user_id,
        "created_at": spec.created_at,
        "updated_at": spec.updated_at,
        "agents": agents,
        "default_for_new_agent": spec.id in _DEFAULT_NEW_AGENT_ARTIFACT_IDS,
        "required_tools": sorted(
            set(required_resource_names("artifact", spec.name, "tool", graph=resource_graph))
            | ({ARTIFACT_LOADER_TOOL_NAME} if is_llm_authored_artifact_type(spec.name) else set())
        ),
        "required_skills": required_resource_names("artifact", spec.name, "skill", graph=resource_graph),
        "llm_authored": is_llm_authored_artifact_type(spec.name),
    }
    if include_body:
        result["body"] = spec.body
    return result


async def _spec_with_agents(
    db, spec: Artifact, *, current_user: AuthenticatedPrincipal, include_body: bool = False
) -> dict:
    """Single-spec variant of ``_spec_to_dict`` that fetches the agent
    bindings inline. Detail/create/update endpoints all need this exact
    shape; pulling it into a helper keeps the inline call sites short."""
    async with db.async_session_factory() as session:
        agents_map = visible_agent_associations(
            await db.get_agent_names_by_artifact([spec.id], session=session), principal=current_user
        )
        resource_graph = await read_skill_dependency_graph(session)
    return _spec_to_dict(
        spec, agents=agents_map.get(spec.id, []), resource_graph=resource_graph, include_body=include_body
    )


def _validate_review_metadata(
    *,
    artifact_name: str,
    actions: dict[str, str | None],
    requires_review: bool,
    review_resolves_on: list[str] | tuple[str, ...],
) -> None:
    malformed_actions = sorted(name for name in actions if re.fullmatch(_ACTION_NAME_PATTERN, name) is None)
    if malformed_actions:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Artifact type '{artifact_name}' actions entries must match {_ACTION_NAME_PATTERN}: "
                f"{', '.join(malformed_actions)}"
            ),
        )

    resolver_names = list(review_resolves_on)
    if requires_review and not resolver_names:
        raise HTTPException(
            status_code=400,
            detail=f"Artifact type '{artifact_name}' requires at least one review_resolves_on action.",
        )
    if not requires_review and resolver_names:
        raise HTTPException(
            status_code=400,
            detail=f"Artifact type '{artifact_name}' cannot declare review_resolves_on unless requires_review is true.",
        )

    malformed_resolvers = sorted(
        name for name in set(resolver_names) if re.fullmatch(_ACTION_NAME_PATTERN, name) is None
    )
    if malformed_resolvers:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Artifact type '{artifact_name}' review_resolves_on entries must match {_ACTION_NAME_PATTERN}: "
                f"{', '.join(malformed_resolvers)}"
            ),
        )

    action_names = set(actions) | set(get_event_actions(artifact_name))
    unknown_resolvers = sorted(set(resolver_names) - action_names)
    if unknown_resolvers:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Artifact type '{artifact_name}' review_resolves_on entries must also be declared in actions: "
                f"{', '.join(unknown_resolvers)}"
            ),
        )


def _validate_mdx_definition(
    *,
    mdx_source: str | None,
    example_data: dict[str, JsonValue] | None,
) -> CustomArtifactDefinition:
    if mdx_source is None or example_data is None:
        raise HTTPException(status_code=400, detail="mdx_source and example_data must be provided together.")
    try:
        return CustomArtifactDefinition.model_validate(
            {
                "mdx": {"source": mdx_source, "catalog_id": "basic"},
                "example_data": example_data,
            }
        )
    except (ValidationError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"Invalid custom artifact definition: {exc}") from exc


def _reject_incompatible_mdx_create_fields(request: ArtifactTypeCreateRequest) -> None:
    incompatible = {
        field
        for field, invalid in {
            "body": bool(request.body),
            "actions": bool(request.actions),
            "requires_review": request.requires_review,
            "review_resolves_on": bool(request.review_resolves_on),
            "supports_streaming": "supports_streaming" in request.model_fields_set and request.supports_streaming,
            "summarizer_name": request.summarizer_name is not None,
        }.items()
        if invalid
    }
    if incompatible:
        raise HTTPException(
            status_code=409,
            detail=f"Custom MDX artifact fields are catalog-managed: {', '.join(sorted(incompatible))}.",
        )


class ArtifactTypeSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    description: str
    label: str
    icon: str
    default_status: str
    in_progress_status: str
    supports_streaming: bool
    display_mode: Literal["panel", "inline"]
    available: bool
    has_custom_renderer: bool
    actions: dict[str, str | None]
    requires_review: bool
    review_resolves_on: list[str]
    origin: Literal["system", "user"]
    editable: bool
    owner_scope: dict[str, Any] | None
    managed: bool
    created_by_user_id: str | None
    created_at: datetime | None
    updated_at: datetime | None
    agents: list[str]
    default_for_new_agent: bool


@router.get("/artifact-type-catalog", response_model=list[ArtifactTypeSummary])
async def get_artifact_type_summaries(
    include_unavailable: Annotated[bool, Query(description="Include unavailable artifact types")] = False,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> list[ArtifactTypeSummary]:
    if include_unavailable:
        await _require_artifact_type_admin(current_user)
    db = await get_database()
    async with db.async_session_factory() as session:
        rows = await list_artifact_summaries(db=db, include_unavailable=include_unavailable, session=session)
        rows = [row for row in rows if is_artifact_exposed_in_catalog(row["name"])]
        agents = visible_agent_associations(
            await db.get_agent_names_by_artifact([row["id"] for row in rows], session=session), principal=current_user
        )
    summaries = []
    for row in rows:
        custom = bool(row["created_by_user_id"])
        owner = row.pop("owner_scope")
        summaries.append(
            ArtifactTypeSummary(
                **row,
                origin="user" if custom else "system",
                editable=custom and can_manage_catalog_owner(owner),
                owner_scope=owner.model_dump() if owner is not None else None,
                managed=False,
                agents=agents.get(row["id"], []),
                default_for_new_agent=row["id"] in _DEFAULT_NEW_AGENT_ARTIFACT_IDS,
            )
        )
    return summaries


@router.get("/artifact-types", summary="List All Artifact Types")
async def get_artifact_types(
    include_unavailable: Annotated[bool, Query(description="Include globally unavailable artifact types")] = False,
    include_archived: Annotated[bool, Query(description="Include archived artifact types")] = False,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    if include_unavailable or include_archived:
        await _require_artifact_type_admin(current_user)
    db = await get_database()
    async with db.async_session_factory() as session:
        specs = await list_artifacts(
            db=db,
            include_unavailable=include_unavailable or include_archived,
            include_archived=include_archived,
            include_body=False,
            session=session,
        )
        specs = [spec for spec in specs if is_artifact_exposed_in_catalog(spec.name)]
        agents_map = visible_agent_associations(
            await db.get_agent_names_by_artifact([s.id for s in specs], session=session), principal=current_user
        )
        resource_graph = await read_skill_dependency_graph(session)
    return [_spec_to_dict(s, agents=agents_map.get(s.id, []), resource_graph=resource_graph) for s in specs]


@router.get(
    "/artifact-types/schemas",
    summary="Get JSON Schemas for All Artifact Types",
    dependencies=[Depends(get_current_user)],
)
async def get_artifact_type_schemas() -> dict[str, dict]:
    """Return JSON-Schema describing each artifact type's content + events.

    Shape::

        {
          "tasks_table": {
            "content": {"type": "object", "properties": {"taskUuids": ...}},
            "events": {
              "task_updated": {"type": "object", "properties": {...}},
              ...
            }
          },
          ...
        }

    Types that declare neither a ``content_schema`` nor an
    ``EventAction(summary_schema=...)`` are omitted. Frontends consume this
    to generate TypeScript types or to runtime-validate outgoing event
    payloads before posting to ``/artifacts/{id}/action``.
    """
    return {name: schema for name, schema in get_all_schemas().items() if is_artifact_exposed_in_catalog(name)}


@router.get(
    "/artifact-types/manifest",
    summary="Get Generated Artifact Manifests",
    dependencies=[Depends(get_current_user)],
)
async def get_artifact_type_manifests() -> list[dict]:
    """Return code-generated artifact manifests for dev tooling and docs."""
    return [manifest for manifest in artifact_manifests() if is_artifact_exposed_in_catalog(manifest["type"])]


@router.get(
    "/artifact-types/{id_or_name}",
    summary="Get Artifact Type",
)
async def get_artifact_type_details(
    id_or_name: str = Path(..., description="Artifact id or name"),
    include_unavailable: Annotated[
        bool, Query(description="Allow reading a globally unavailable artifact type")
    ] = False,
    include_archived: Annotated[bool, Query(description="Allow reading an archived artifact type")] = False,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    if include_archived:
        await _require_artifact_type_admin(current_user)
    db = await get_database()
    if include_archived:
        spec = await get_artifact(db, id_or_name, include_unavailable=True, include_archived=True)
    else:
        spec = await get_artifact(db, id_or_name, include_unavailable=include_unavailable)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"Artifact type '{id_or_name}' not found")
    _require_catalog_exposed_artifact(spec, id_or_name)
    return await _spec_with_agents(db, spec, current_user=current_user, include_body=True)


@router.post("/artifact-types", summary="Create Tenant Artifact Type")
async def create_artifact_type(
    request: ArtifactTypeCreateRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    await _require_artifact_type_write(current_user)
    selected_path = selected_catalog_scope()
    if not is_artifact_exposed_in_catalog(request.name):
        raise HTTPException(status_code=409, detail="Artifact type name is unavailable.")
    if request.name in INTERNAL_ARTIFACT_TYPES:
        raise HTTPException(
            status_code=409,
            detail=f"Artifact type '{request.name}' is reserved for internal use.",
        )
    db = await get_database()
    if await get_artifact(db, request.name, include_unavailable=True) is not None:
        raise HTTPException(status_code=409, detail=f"Artifact type '{request.name}' already exists.")
    _validate_review_metadata(
        artifact_name=request.name,
        actions=request.actions,
        requires_review=request.requires_review,
        review_resolves_on=request.review_resolves_on,
    )
    definition: CustomArtifactDefinition | None = None
    if request.mdx_source is not None or request.example_data is not None:
        _reject_incompatible_mdx_create_fields(request)
        definition = _validate_mdx_definition(
            mdx_source=request.mdx_source,
            example_data=request.example_data,
        )
    if definition is not None:
        body = build_custom_artifact_mdx_teaching_prompt(
            name=request.name,
            label=request.label,
            description=request.description,
            example_data=dict(definition.example_data),
            mdx_source=definition.mdx.source,
        )
    elif request.body is None:
        raise HTTPException(
            status_code=422,
            detail="body is required: it is the tag contract load_artifact_spec serves before the type is emitted.",
        )
    else:
        body = request.body
    _require_loadable_spec_body(body)
    try:
        row = await db.create_db_artifact(
            name=request.name,
            description=request.description,
            body=body,
            label=request.label,
            icon=request.icon,
            default_status=request.default_status,
            in_progress_status=request.in_progress_status,
            actions=request.actions,
            requires_review=request.requires_review,
            review_resolves_on=request.review_resolves_on,
            supports_streaming=False if definition is not None else request.supports_streaming,
            display_mode=request.display_mode,
            summarizer_name=request.summarizer_name,
            mdx_source=definition.mdx.source if definition is not None else None,
            example_data=dict(definition.example_data) if definition is not None else None,
            created_by_user_id=current_user.user_id,
            # The directory root uses the tenant-wide catalog; only children have private owners.
            owner_scope=selected_path[-1] if len(selected_path) > 1 else None,
            available=True,
        )
    except IntegrityError as exc:
        if sqlstate(exc) != PG_UNIQUE_VIOLATION:
            raise
        raise HTTPException(status_code=409, detail=f"Artifact type '{request.name}' already exists.") from exc
    spec = await get_artifact(db, row["id"], include_unavailable=True)
    if spec is None:
        raise HTTPException(status_code=500, detail="Created row not found")
    _invalidate_artifact_catalog_caches(current_user.tenant_name)
    return await _spec_with_agents(db, spec, current_user=current_user, include_body=True)


@router.post("/artifact-types/from-draft/{draft_id}", summary="Save Custom Artifact Draft")
async def create_artifact_type_from_draft(
    draft_id: Annotated[str, Path(description="Custom artifact draft instance id")],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
    http_request: Request,
    authoring_context: Annotated[
        CustomArtifactAuthoringContext | None,
        Body(description="Explicit replacement for the draft's authoring details"),
    ] = None,
) -> dict[str, Any]:
    await _require_artifact_type_write(current_user)
    selection = cached_catalog_scope_selection(http_request, current_user)
    if selection is None and selected_scope_headers_present(http_request):
        selection = await resolve_admin_scope_selection(http_request, current_user, scope_label="Artifact creation")
    creation_scope_path = tuple(segment.ref for segment in selection[1].segments) if selection is not None else ()
    db = await get_database()
    draft = await db.get_artifact(draft_id)
    if draft is None or draft.artifact_type != CUSTOM_ARTIFACT_DRAFT_TYPE:
        raise HTTPException(status_code=404, detail="Custom artifact draft not found.")
    partition = (
        selected_scope_partition(
            principal_with_verified_scope(current_user, provider_id=selection[0], scope_path=selection[1])
        )
        if selection is not None
        else current_runtime_scope_partition()
    )
    with bound_scope_partition(partition):
        await require_conversation_access(
            draft.conversation_id,
            current_user.user_id,
            required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL,
        )
        try:
            artifact_id = await finalize_custom_artifact_draft(
                draft_id,
                user_id=current_user.user_id,
                authoring_context=authoring_context,
                creation_scope_path=creation_scope_path,
            )
        except CustomArtifactDraftNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Custom artifact draft not found.") from exc
        except CustomArtifactDraftAuthoringDetailsError as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "artifact_authoring_details_invalid",
                    "message": str(exc),
                    "authoring_context": exc.authoring_context,
                },
            ) from exc
        except CustomArtifactDraftInvalidError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    _invalidate_artifact_catalog_caches(current_user.tenant_name)
    spec = await get_artifact(db, str(artifact_id), include_unavailable=True)
    if spec is None:
        raise HTTPException(status_code=500, detail="Saved custom artifact not found.")
    return await _spec_with_agents(db, spec, current_user=current_user, include_body=True)


@router.put("/artifact-types/{id_or_name}", summary="Update Tenant Artifact Type")
async def update_artifact_type(
    request: ArtifactTypeUpdateRequest,
    id_or_name: str = Path(..., description="Artifact id or name"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    await _require_artifact_type_write(current_user)
    db = await get_database()
    spec = await get_artifact(db, id_or_name, include_unavailable=True)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"Artifact type '{id_or_name}' not found.")
    _require_catalog_exposed_artifact(spec, id_or_name)
    _guard_editable_artifact(spec)
    is_legacy_renderer = spec.render_spec is not None
    is_mdx_renderer = spec.mdx_source is not None
    if is_legacy_renderer:
        unsupported_fields = request.model_fields_set - {"label", "description"}
        if unsupported_fields:
            raise HTTPException(
                status_code=409,
                detail="Legacy custom artifact renderers are preserved; only label and description can be edited.",
            )
    if is_mdx_renderer:
        unsupported_fields = request.model_fields_set - {
            "label",
            "description",
            "mdx_source",
            "example_data",
        }
        if unsupported_fields:
            raise HTTPException(
                status_code=409,
                detail="Custom MDX artifacts allow only label, description, mdx_source, and example_data updates.",
            )
    elif request.model_fields_set.intersection({"mdx_source", "example_data"}):
        raise HTTPException(
            status_code=409,
            detail="An existing artifact type cannot be converted to an MDX renderer in place.",
        )
    next_requires_review = request.requires_review if request.requires_review is not None else spec.requires_review
    if request.review_resolves_on is not None:
        next_review_resolves_on = request.review_resolves_on
        review_resolves_on_update = request.review_resolves_on
    elif request.requires_review is False:
        next_review_resolves_on = []
        review_resolves_on_update = []
    else:
        next_review_resolves_on = spec.review_resolves_on
        review_resolves_on_update = None
    _validate_review_metadata(
        artifact_name=spec.name,
        actions=request.actions if request.actions is not None else spec.actions,
        requires_review=next_requires_review,
        review_resolves_on=next_review_resolves_on,
    )
    body_update = request.body
    mdx_source_update: str | None = None
    example_data_update: dict[str, JsonValue] | None = None
    if is_legacy_renderer and (request.label is not None or request.description is not None):
        definition = LegacyCustomArtifactDefinition.model_validate(
            {
                "render_spec": spec.render_spec,
                "example_content": spec.example_content,
            }
        )
        body_update = build_legacy_custom_artifact_teaching_prompt(
            name=spec.name,
            label=request.label if request.label is not None else spec.label,
            description=request.description if request.description is not None else spec.description,
            render_spec=definition.render_spec,
            example_content=dict(definition.example_content),
        )
    elif is_mdx_renderer:
        effective_source = request.mdx_source if "mdx_source" in request.model_fields_set else spec.mdx_source
        effective_data = request.example_data if "example_data" in request.model_fields_set else spec.example_data
        definition = _validate_mdx_definition(mdx_source=effective_source, example_data=effective_data)
        mdx_source_update = definition.mdx.source
        example_data_update = dict(definition.example_data)
        body_update = build_custom_artifact_mdx_teaching_prompt(
            name=spec.name,
            label=request.label if request.label is not None else spec.label,
            description=request.description if request.description is not None else spec.description,
            example_data=example_data_update,
            mdx_source=definition.mdx.source,
        )

    if body_update is not None:
        _require_loadable_spec_body(body_update)
    artifact_updates = {
        "description": request.description,
        "body": body_update,
        "label": request.label,
        "icon": request.icon,
        "default_status": request.default_status,
        "in_progress_status": request.in_progress_status,
        "actions": request.actions,
        "requires_review": request.requires_review,
        "review_resolves_on": review_resolves_on_update,
        "supports_streaming": False if is_legacy_renderer or is_mdx_renderer else request.supports_streaming,
        "display_mode": request.display_mode,
        "summarizer_name": request.summarizer_name,
        "mdx_source": mdx_source_update,
        "example_data": example_data_update,
    }
    review_projection_fields = {
        "requires_review",
        "review_resolves_on",
        "label",
        "summarizer_name",
    }
    review_marker_projection_factory: (
        Callable[
            [dict[str, Any]],
            ArtifactReviewMarkerProjection,
        ]
        | None
    ) = None
    if request.model_fields_set.intersection(review_projection_fields):

        def _projection_from_updated_row(row: dict[str, Any]) -> ArtifactReviewMarkerProjection:
            updated_spec = replace(
                spec,
                label=row["label"],
                requires_review=row["requires_review"],
                review_resolves_on=tuple(row["review_resolves_on"]),
                summarizer_name=row["summarizer_name"],
                updated_at=row["updated_at"],
            )
            return artifact_review_marker_projection(updated_spec, allow_missing_resolved=True)

        review_marker_projection_factory = _projection_from_updated_row
    row = await db.update_db_artifact(
        spec.id,
        spec.name,
        review_marker_projection_factory,
        **artifact_updates,
    )
    if not row:
        raise HTTPException(status_code=404, detail=f"Artifact type '{id_or_name}' not found.")
    _invalidate_artifact_catalog_caches(current_user.tenant_name)
    fresh = await get_artifact(db, spec.id, include_unavailable=True)
    if fresh is None:
        raise HTTPException(status_code=500, detail="Updated artifact type not found")
    return await _spec_with_agents(db, fresh, current_user=current_user, include_body=True)


@router.post(
    "/artifact-types/{id_or_name}/archive",
    summary="Archive Tenant Artifact Type",
    response_model=MessageResponse,
)
async def archive_artifact_type(
    id_or_name: str = Path(..., description="Artifact id or name"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    await _require_artifact_type_write(current_user)
    db = await get_database()
    spec = await get_artifact(db, id_or_name, include_unavailable=True, include_archived=True)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"Artifact type '{id_or_name}' not found.")
    _require_catalog_exposed_artifact(spec, id_or_name)
    _guard_editable_artifact(spec)
    if not spec.is_active:
        return MessageResponse(message=f"Artifact type '{spec.name}' archived.")
    archived = await db.archive_db_artifact(spec.id, spec.name)
    if not archived:
        raise HTTPException(status_code=404, detail=f"Artifact type '{id_or_name}' not found.")
    _invalidate_artifact_catalog_caches(current_user.tenant_name)
    await invalidate_tenant_runtime_caches(tools=True, operation="artifact type archival")
    return MessageResponse(message=f"Artifact type '{spec.name}' archived.")


@router.post(
    "/artifact-types/{id_or_name}/restore",
    summary="Restore Tenant Artifact Type",
    response_model=MessageResponse,
)
async def restore_artifact_type(
    id_or_name: str = Path(..., description="Artifact id or name"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    await _require_artifact_type_write(current_user)
    db = await get_database()
    spec = await get_artifact(db, id_or_name, include_unavailable=True, include_archived=True)
    if spec is None or spec.is_active:
        raise HTTPException(status_code=404, detail=f"Archived artifact type '{id_or_name}' not found.")
    _require_catalog_exposed_artifact(spec, id_or_name)
    _guard_editable_artifact(spec)
    try:
        restored = await db.restore_db_artifact(spec.id)
    except IntegrityError as exc:
        if sqlstate(exc) != PG_UNIQUE_VIOLATION:
            raise
        raise HTTPException(
            status_code=409,
            detail=f"Artifact type '{spec.name}' cannot be restored while another active type uses that name.",
        ) from exc
    if restored is None:
        raise HTTPException(status_code=404, detail=f"Archived artifact type '{id_or_name}' not found.")
    _invalidate_artifact_catalog_caches(current_user.tenant_name)
    await invalidate_tenant_runtime_caches(tools=True, operation="artifact type restoration")
    return MessageResponse(message=f"Artifact type '{spec.name}' restored.")


@router.patch("/artifact-types/{id_or_name}/availability", summary="Set Artifact Type Availability")
async def update_artifact_type_availability(
    request: ArtifactTypeAvailabilityUpdate,
    id_or_name: str = Path(..., description="Artifact id or name"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    await _require_artifact_type_write(current_user)
    db = await get_database()
    spec = await get_artifact(db, id_or_name, include_unavailable=True)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"Artifact type '{id_or_name}' not found.")
    _require_catalog_exposed_artifact(spec, id_or_name)
    row = await db.set_db_artifact_available(spec.id, request.available)
    if not row:
        raise HTTPException(status_code=404, detail=f"Artifact type '{id_or_name}' not found.")
    _invalidate_artifact_catalog_caches(current_user.tenant_name)
    await invalidate_tenant_runtime_caches(tools=True, operation="artifact type availability update")
    fresh = await get_artifact(db, spec.id, include_unavailable=True)
    if fresh is None:
        raise HTTPException(status_code=500, detail="Updated artifact type not found")
    return await _spec_with_agents(db, fresh, current_user=current_user, include_body=True)


@router.get(
    "/agents/{id}/artifacts",
    summary="List Agent Artifacts",
)
async def get_agent_artifacts(
    id: str = Path(..., description="The agent ID"),
    include_unavailable: Annotated[
        bool, Query(description="Include assigned artifacts that are globally unavailable")
    ] = False,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    if include_unavailable:
        await _require_artifact_type_admin(current_user)
    db = await get_database()
    async with agent_metadata_read_session(db, agent_id=id) as session:
        agent = await get_active_agent_catalog_entry(id, session=session)
        agent_db_id = _resolve_agent_db_id(agent, id)
        specs = await list_artifacts(
            db=db, agent_id=agent_db_id, include_unavailable=include_unavailable, session=session
        )
        specs = [spec for spec in specs if is_artifact_exposed_in_catalog(spec.name)]
        agents_map = visible_agent_associations(
            await db.get_agent_names_by_artifact([s.id for s in specs], session=session), principal=current_user
        )
        resource_graph = await read_skill_dependency_graph(session)
    return [_spec_to_dict(s, agents=agents_map.get(s.id, []), resource_graph=resource_graph) for s in specs]


@router.post(
    "/agents/{id}/artifacts/{artifact_id}",
    summary="Attach Artifact Type to Agent",
    response_model=MessageResponse,
)
async def attach_artifact_to_agent(
    id: str = Path(..., description="The agent ID"),
    artifact_id: str = Path(..., description="Artifact type ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    await _require_artifact_type_write(current_user)
    agent = await get_agent_by_id(id)
    db = await get_database()
    spec = await get_artifact(db, artifact_id, include_unavailable=True)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"Artifact type '{artifact_id}' not found")
    _require_catalog_exposed_artifact(spec, artifact_id)
    if not spec.available:
        raise HTTPException(
            status_code=409,
            detail=f"Artifact type '{spec.name}' is unavailable and cannot be assigned to an agent",
        )
    agent_db_id = _resolve_agent_db_id(agent, id)
    await attach_agent_resource_with_required_tools(
        db,
        agent_db_id,
        resource_type="artifact",
        resource_id=spec.id,
        operation="artifact attachment",
    )
    _invalidate_artifact_catalog_caches(current_user.tenant_name)
    return MessageResponse(message=f"Artifact type '{artifact_id}' attached to agent '{id}'")


@router.delete(
    "/agents/{id}/artifacts/{artifact_id}",
    summary="Detach Artifact Type from Agent",
    response_model=MessageResponse,
)
async def detach_artifact_from_agent(
    id: str = Path(..., description="The agent ID"),
    artifact_id: str = Path(..., description="Artifact type ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    await _require_artifact_type_write(current_user)
    agent = await get_agent_by_id(id)
    db = await get_database()
    spec = await get_artifact(db, artifact_id, include_unavailable=True)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"Artifact type '{artifact_id}' not found")
    _require_catalog_exposed_artifact(spec, artifact_id)
    agent_db_id = _resolve_agent_db_id(agent, id)
    await detach_agent_resource(
        agent_db_id,
        unassign=lambda: db.unassign_artifact(agent_db_id, spec.id),
        not_assigned_detail=f"Artifact type '{artifact_id}' not assigned to agent '{id}'",
        operation="artifact detachment",
    )
    _invalidate_artifact_catalog_caches(current_user.tenant_name)
    return MessageResponse(message=f"Artifact type '{artifact_id}' detached from agent '{id}'")
