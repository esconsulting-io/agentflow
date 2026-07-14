"""
Artifact Type API Endpoints (catalog, not instances).

Distinct from ``app/endpoints/artifacts.py`` which exposes operations on
artifact INSTANCES (state, content, actions). This module exposes the
artifact TYPE catalog (the ``artifacts`` table), tenant CRUD, and per-agent
attach/detach via the ``agent_artifacts`` junction. Layout parallels
``app/endpoints/skills.py`` (admin guard, CRUD, agent junction helpers).
"""

from __future__ import annotations

import re
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError

from app.endpoints.control_plane_permissions import require_artifact_scope_for_machine
from app.endpoints.principal_guards import require_tenant_admin_principal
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
from config.settings import MAIN_AGENT_NAME
from framework.agents.identity import is_main_agent
from framework.artifacts import Artifact, get_all_schemas, get_artifact, get_event_actions, list_artifacts
from framework.artifacts.action_metadata import resolve_artifact_action_surface
from framework.artifacts.defaults import get_artifact_runtime_config
from framework.artifacts.manifest import artifact_manifests
from framework.database._sqlstate import PG_UNIQUE_VIOLATION, sqlstate
from framework.database.connection import get_database
from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache
from framework.services.conversation_service import ConversationService
from framework.streaming.artifact_parsers import invalidate_tenant_artifact_type_cache


def _invalidate_artifact_catalog_caches(tenant_name: str) -> None:
    """Invalidate both the streaming-type parser cache and the tenant's
    prompt block cache.

    The streaming cache (``invalidate_tenant_artifact_type_cache``) keeps the
    artifact parser state fresh; the prompt block cache drives the
    ``<available_artifacts>`` catalog the LLM sees. Mutations to tenant
    artifact types must bust both across every user in the tenant (not just
    the caller) to avoid up-to-5-minute staleness on either path.
    """
    invalidate_tenant_artifact_type_cache(tenant_name)
    invalidate_tenant_prompt_block_cache(tenant_name)


router = APIRouter(tags=["artifact-types"])


async def _require_artifact_type_admin(current_user: AuthenticatedPrincipal) -> None:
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
_NAME_PATTERN = r"^[a-z0-9_]+$"
ArtifactDisplayMode = Literal["panel", "canvas", "inline"]


def _is_custom_artifact(spec: Artifact) -> bool:
    return bool(spec.created_by_user_id)


def _guard_editable_artifact(spec: Artifact) -> None:
    if not _is_custom_artifact(spec):
        raise HTTPException(
            status_code=409,
            detail=f"Artifact type '{spec.name}' is system-managed and cannot be edited from settings.",
        )


class ArtifactTypeCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=64, pattern=_NAME_PATTERN)
    description: str = Field(min_length=1, max_length=1024)
    body: str = ""  # teaching prompt
    label: str = Field(min_length=1, max_length=255)
    icon: str = Field(default="sparkles", min_length=1, max_length=100)
    default_status: str = Field(default="Draft", min_length=1, max_length=64)
    in_progress_status: str = Field(default="", max_length=64)
    actions: dict[str, str | None] = Field(default_factory=dict)
    requires_review: bool = False
    review_resolves_on: list[str] = Field(default_factory=list)
    supports_streaming: bool = True
    display_mode: ArtifactDisplayMode = "panel"
    summarizer_name: str | None = Field(default=None, max_length=64)


class ArtifactTypeUpdateRequest(BaseModel):
    description: str | None = Field(default=None, max_length=1024)
    body: str | None = None
    label: str | None = Field(default=None, max_length=255)
    icon: str | None = Field(default=None, min_length=1, max_length=100)
    default_status: str | None = Field(default=None, min_length=1, max_length=64)
    in_progress_status: str | None = Field(default=None, max_length=64)
    actions: dict[str, str | None] | None = None
    requires_review: bool | None = None
    review_resolves_on: list[str] | None = None
    supports_streaming: bool | None = None
    display_mode: ArtifactDisplayMode | None = None
    summarizer_name: str | None = Field(default=None, max_length=64)


class ArtifactTypeAvailabilityUpdate(ResourceAvailabilityUpdate):
    pass


class ArtifactTypeRegistrationUpdate(ResourceAvailabilityUpdate):
    pass


def _spec_to_dict(spec: Artifact, *, agents: list[str], include_body: bool = False) -> dict:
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
        "available": spec.is_available,
        "available_in_catalog": spec.is_available_in_catalog,
        "registered_to_agent": spec.is_registered_to_agent,
        "origin": "custom" if custom else "system",
        "editable": custom,
        "managed": False,
        "created_by_user_id": spec.created_by_user_id,
        "created_at": spec.created_at,
        "updated_at": spec.updated_at,
        "agents": agents,
    }
    if include_body:
        result["body"] = spec.body
    return result


async def _spec_with_agents(db, spec: Artifact, *, include_body: bool = False) -> dict:
    """Single-spec variant of ``_spec_to_dict`` that fetches the agent
    bindings inline. Detail/create/update endpoints all need this exact
    shape; pulling it into a helper keeps the inline call sites short."""
    agents_map = await db.get_agent_names_by_artifact([spec.id])
    return _spec_to_dict(spec, agents=agents_map.get(spec.id, []), include_body=include_body)


def _guard_main_agent_artifact_assignment(agent) -> None:
    if is_main_agent(agent):
        raise HTTPException(
            status_code=409,
            detail=f"Artifact types must remain registered to {MAIN_AGENT_NAME}.",
        )


async def _get_main_agent_db_id(db) -> str:
    agent = await db.get_agent_by_name(MAIN_AGENT_NAME)
    agent_id = getattr(agent, "id", None)
    if not isinstance(agent_id, str) or not agent_id:
        raise HTTPException(
            status_code=500,
            detail=f"{MAIN_AGENT_NAME} is missing from the tenant agent catalog.",
        )
    return agent_id


def _validate_review_metadata(
    *,
    artifact_name: str,
    actions: dict[str, str | None],
    requires_review: bool,
    review_resolves_on: list[str] | tuple[str, ...],
) -> None:
    malformed_actions = sorted(name for name in actions if re.fullmatch(_NAME_PATTERN, name) is None)
    if malformed_actions:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Artifact type '{artifact_name}' actions entries must match {_NAME_PATTERN}: "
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

    malformed_resolvers = sorted(name for name in set(resolver_names) if re.fullmatch(_NAME_PATTERN, name) is None)
    if malformed_resolvers:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Artifact type '{artifact_name}' review_resolves_on entries must match {_NAME_PATTERN}: "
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


@router.get("/artifact-types", summary="List All Artifact Types")
async def get_artifact_types(
    include_disabled: Annotated[bool, Query(description="Include globally disabled artifact types")] = False,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    if include_disabled:
        await _require_artifact_type_admin(current_user)
    db = await get_database()
    specs = await list_artifacts(db=db, include_disabled=include_disabled)
    agents_map = await db.get_agent_names_by_artifact([s.id for s in specs])
    return [_spec_to_dict(s, agents=agents_map.get(s.id, [])) for s in specs]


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
    return get_all_schemas()


@router.get(
    "/artifact-types/manifest",
    summary="Get Generated Artifact Manifests",
    dependencies=[Depends(get_current_user)],
)
async def get_artifact_type_manifests() -> list[dict]:
    """Return code-generated artifact manifests for dev tooling and docs."""
    return artifact_manifests()


@router.get(
    "/artifact-types/{id_or_name}",
    summary="Get Artifact Type",
)
async def get_artifact_type_details(
    id_or_name: str = Path(..., description="Artifact id or name"),
    include_disabled: Annotated[bool, Query(description="Allow reading a globally disabled artifact type")] = False,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    if include_disabled:
        await _require_artifact_type_admin(current_user)
    db = await get_database()
    spec = await get_artifact(db, id_or_name, include_disabled=include_disabled)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"Artifact type '{id_or_name}' not found")
    return await _spec_with_agents(db, spec, include_body=True)


@router.post("/artifact-types", summary="Create Tenant Artifact Type")
async def create_artifact_type(
    request: ArtifactTypeCreateRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    await _require_artifact_type_write(current_user)
    db = await get_database()
    if await get_artifact(db, request.name, include_disabled=True) is not None:
        raise HTTPException(status_code=409, detail=f"Artifact type '{request.name}' already exists.")
    _validate_review_metadata(
        artifact_name=request.name,
        actions=request.actions,
        requires_review=request.requires_review,
        review_resolves_on=request.review_resolves_on,
    )
    main_agent_id = await _get_main_agent_db_id(db)
    try:
        row = await db.create_db_artifact_assigned_to_agent(
            agent_id=main_agent_id,
            name=request.name,
            description=request.description,
            body=request.body,
            label=request.label,
            icon=request.icon,
            default_status=request.default_status,
            in_progress_status=request.in_progress_status,
            actions=request.actions,
            requires_review=request.requires_review,
            review_resolves_on=request.review_resolves_on,
            supports_streaming=request.supports_streaming,
            display_mode=request.display_mode,
            summarizer_name=request.summarizer_name,
            created_by_user_id=current_user.user_id,
        )
    except IntegrityError as exc:
        if sqlstate(exc) != PG_UNIQUE_VIOLATION:
            raise
        raise HTTPException(
            status_code=409,
            detail=f"Artifact type '{request.name}' already exists or was previously deleted.",
        ) from exc
    spec = await get_artifact(db, row["id"], include_disabled=True)
    if spec is None:
        raise HTTPException(status_code=500, detail="Created row not found")
    _invalidate_artifact_catalog_caches(current_user.tenant_name)
    return await _spec_with_agents(db, spec, include_body=True)


@router.put("/artifact-types/{id_or_name}", summary="Update Tenant Artifact Type")
async def update_artifact_type(
    request: ArtifactTypeUpdateRequest,
    id_or_name: str = Path(..., description="Artifact id or name"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    await _require_artifact_type_write(current_user)
    db = await get_database()
    spec = await get_artifact(db, id_or_name, include_disabled=True)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"Artifact type '{id_or_name}' not found.")
    _guard_editable_artifact(spec)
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
    row = await db.update_db_artifact(
        spec.id,
        description=request.description,
        body=request.body,
        label=request.label,
        icon=request.icon,
        default_status=request.default_status,
        in_progress_status=request.in_progress_status,
        actions=request.actions,
        requires_review=request.requires_review,
        review_resolves_on=review_resolves_on_update,
        supports_streaming=request.supports_streaming,
        display_mode=request.display_mode,
        summarizer_name=request.summarizer_name,
    )
    if not row:
        raise HTTPException(status_code=404, detail=f"Artifact type '{id_or_name}' not found.")
    if spec.requires_review and not next_requires_review:
        await ConversationService.resolve_artifact_review_markers(spec.name)
    _invalidate_artifact_catalog_caches(current_user.tenant_name)
    fresh = await get_artifact(db, spec.id, include_disabled=True)
    return await _spec_with_agents(db, fresh or spec, include_body=True)


@router.delete(
    "/artifact-types/{id_or_name}",
    summary="Delete Tenant Artifact Type",
    response_model=MessageResponse,
)
async def delete_artifact_type(
    id_or_name: str = Path(..., description="Artifact id or name"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    await _require_artifact_type_write(current_user)
    db = await get_database()
    spec = await get_artifact(db, id_or_name, include_disabled=True)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"Artifact type '{id_or_name}' not found.")
    _guard_editable_artifact(spec)
    # ``delete_db_artifact`` deactivates agent_artifacts rows before the
    # catalog row is soft-deleted, including the mandatory MainAgent link.
    deleted = await db.delete_db_artifact(spec.id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Artifact type '{id_or_name}' not found.")
    await ConversationService.resolve_artifact_review_markers(spec.name)
    _invalidate_artifact_catalog_caches(current_user.tenant_name)
    await invalidate_tenant_runtime_caches(tools=False, operation="artifact type deletion")
    return MessageResponse(message=f"Artifact type '{spec.name}' deleted.")


@router.patch("/artifact-types/{id_or_name}/enabled", summary="Set Artifact Type Availability")
async def update_artifact_type_availability(
    request: ArtifactTypeAvailabilityUpdate,
    id_or_name: str = Path(..., description="Artifact id or name"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    await _require_artifact_type_write(current_user)
    db = await get_database()
    spec = await get_artifact(db, id_or_name, include_disabled=True)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"Artifact type '{id_or_name}' not found.")
    row = await db.set_db_artifact_available(spec.id, request.enabled)
    if not row:
        raise HTTPException(status_code=404, detail=f"Artifact type '{id_or_name}' not found.")
    _invalidate_artifact_catalog_caches(current_user.tenant_name)
    await invalidate_tenant_runtime_caches(tools=False, operation="artifact type availability update")
    fresh = await get_artifact(db, spec.id, include_disabled=True)
    return await _spec_with_agents(db, fresh or spec, include_body=True)


@router.get(
    "/agents/{id}/artifacts",
    summary="List Agent Artifacts",
)
async def get_agent_artifacts(
    id: str = Path(..., description="The agent ID"),
    include_disabled: Annotated[bool, Query(description="Include disabled agent-artifact assignments")] = False,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    if include_disabled:
        await _require_artifact_type_admin(current_user)
    agent = await get_agent_by_id(id)
    db = await get_database()
    agent_db_id = _resolve_agent_db_id(agent, id)
    specs = await list_artifacts(db=db, agent_id=agent_db_id, include_disabled=include_disabled)
    agents_map = await db.get_agent_names_by_artifact([s.id for s in specs])
    return [_spec_to_dict(s, agents=agents_map.get(s.id, [])) for s in specs]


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
    spec = await get_artifact(db, artifact_id, include_disabled=True)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"Artifact type '{artifact_id}' not found")
    if not spec.is_available_in_catalog:
        raise HTTPException(
            status_code=409,
            detail=f"Artifact type '{spec.name}' is unavailable in the catalog and cannot be registered to an agent",
        )
    # MainAgent is the root artifact catalog owner: every available artifact
    # type may be attached to it, but detach/disable paths below keep that
    # registration from being accidentally removed.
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


@router.patch(
    "/agents/{id}/artifacts/{artifact_id}/enabled",
    summary="Set Agent Artifact Type Registration",
)
async def update_agent_artifact_registration(
    request: ArtifactTypeRegistrationUpdate,
    id: str = Path(..., description="The agent ID"),
    artifact_id: str = Path(..., description="Artifact type ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    await _require_artifact_type_write(current_user)
    agent = await get_agent_by_id(id)
    db = await get_database()
    spec = await get_artifact(db, artifact_id, include_disabled=True)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"Artifact type '{artifact_id}' not found")
    if request.enabled and not spec.is_available_in_catalog:
        raise HTTPException(
            status_code=409,
            detail=f"Artifact type '{spec.name}' is unavailable in the catalog and cannot be registered to an agent",
        )
    if not request.enabled:
        _guard_main_agent_artifact_assignment(agent)
    agent_db_id = _resolve_agent_db_id(agent, id)
    if request.enabled:
        await attach_agent_resource_with_required_tools(
            db,
            agent_db_id,
            resource_type="artifact",
            resource_id=spec.id,
            operation="artifact enablement",
        )
    else:
        await detach_agent_resource(
            agent_db_id,
            unassign=lambda: db.unassign_artifact(agent_db_id, spec.id),
            not_assigned_detail=f"Artifact type '{artifact_id}' not assigned to agent '{id}'",
            operation="artifact disablement",
        )
    _invalidate_artifact_catalog_caches(current_user.tenant_name)
    specs = await list_artifacts(db=db, agent_id=agent_db_id, include_disabled=True)
    updated = next((item for item in specs if item.id == spec.id), None)
    if updated is None:
        raise HTTPException(status_code=500, detail="Updated artifact type assignment not found")
    agents_map = await db.get_agent_names_by_artifact([updated.id])
    return _spec_to_dict(updated, agents=agents_map.get(updated.id, []))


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
    spec = await get_artifact(db, artifact_id, include_disabled=True)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"Artifact type '{artifact_id}' not found")
    _guard_main_agent_artifact_assignment(agent)
    agent_db_id = _resolve_agent_db_id(agent, id)
    await detach_agent_resource(
        agent_db_id,
        unassign=lambda: db.unassign_artifact(agent_db_id, spec.id),
        not_assigned_detail=f"Artifact type '{artifact_id}' not assigned to agent '{id}'",
        operation="artifact detachment",
    )
    _invalidate_artifact_catalog_caches(current_user.tenant_name)
    return MessageResponse(message=f"Artifact type '{artifact_id}' detached from agent '{id}'")
