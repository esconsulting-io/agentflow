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
import uuid as _uuid

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, Field
from sqlalchemy import text as sa_text

from app.endpoints.principal_guards import require_tenant_admin_principal
from app.endpoints.shared import MessageResponse, get_agent_by_id
from app.middleware.auth0_middleware import Auth0User, get_current_user
from framework.artifacts import Artifact, get_all_schemas, get_artifact, get_event_actions, list_artifacts
from framework.artifacts.defaults import get_artifact_runtime_config
from framework.database.connection import get_database
from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache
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


async def _require_artifact_type_admin(current_user: Auth0User) -> None:
    await require_tenant_admin_principal(current_user, detail="Tenant admin scope required for artifact type changes.")


# Snake-case (not kebab like skills): artifact names double as XML tag
# names the LLM emits (<my_type>...</my_type>) and as keys for the Python
# summarizer registry (_SUMMARIZERS["my_type"]). Underscores keep both
# uses clean; hyphens would force tag quoting and block Python identifier
# pairing.
_NAME_PATTERN = r"^[a-z0-9_]+$"


class ArtifactTypeCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=64, pattern=_NAME_PATTERN)
    description: str = Field(min_length=1, max_length=1024)
    body: str = ""  # teaching prompt
    label: str = Field(min_length=1, max_length=255)
    icon: str = "sparkles"
    default_status: str = "Draft"
    streaming_status: str = ""
    actions: dict[str, str | None] = Field(default_factory=dict)
    requires_review: bool = False
    review_resolves_on: list[str] = Field(default_factory=list)
    supports_streaming: bool = True
    display_mode: str = "panel"
    summarizer_name: str | None = None


class ArtifactTypeUpdateRequest(BaseModel):
    description: str | None = Field(default=None, max_length=1024)
    body: str | None = None
    label: str | None = Field(default=None, max_length=255)
    icon: str | None = None
    default_status: str | None = None
    streaming_status: str | None = None
    actions: dict[str, str | None] | None = None
    requires_review: bool | None = None
    review_resolves_on: list[str] | None = None
    supports_streaming: bool | None = None
    display_mode: str | None = None
    summarizer_name: str | None = None


def _spec_to_dict(spec: Artifact, *, agents: list[str], include_body: bool = False) -> dict:
    runtime_config = get_artifact_runtime_config(spec.name, supports_streaming=spec.supports_streaming)
    result = {
        "id": spec.id,
        "name": spec.name,
        "description": spec.description,
        "label": spec.label,
        "icon": spec.icon,
        "default_status": spec.default_status,
        "streaming_status": spec.streaming_status,
        "actions": dict(spec.actions),
        "requires_review": spec.requires_review,
        "review_resolves_on": list(spec.review_resolves_on),
        "supports_streaming": spec.supports_streaming,
        "display_mode": spec.display_mode,
        "auto_open": runtime_config["auto_open"],
        "stream_progress": runtime_config["stream_progress"],
        "stream_result": runtime_config["stream_result"],
        "summarizer_name": spec.summarizer_name,
        "agents": agents,
    }
    if include_body:
        result["body"] = spec.body
    return result


async def _agents_by_artifact_type(db, artifact_type_ids: list[str]) -> dict[str, list[str]]:
    """``{artifact_type_id: [agent_name, ...]}`` from ``agent_artifacts`` joined to ``agents``.

    Every input id is keyed in the result (empty list when no active bindings)
    so callers can index without checks. Mirrors the equivalent helpers in
    ``app/endpoints/skills.py`` and ``app/endpoints/knowledge_bases/list_get.py``.
    """
    mapping: dict[str, list[str]] = {tid: [] for tid in artifact_type_ids}
    if not artifact_type_ids:
        return mapping
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa_text(
                "SELECT j.artifact_id::text, a.name "
                "FROM agent_artifacts j JOIN agents a ON a.id = j.agent_id "
                "WHERE j.is_active = true AND a.is_active = true "
                "AND j.artifact_id = ANY(:ids) "
                "ORDER BY j.artifact_id, a.name"
            ),
            {"ids": [_uuid.UUID(tid) for tid in artifact_type_ids]},
        )
        for artifact_type_id, agent_name in result.all():
            mapping[artifact_type_id].append(agent_name)
    return mapping


async def _spec_with_agents(db, spec: Artifact, *, include_body: bool = False) -> dict:
    """Single-spec variant of ``_spec_to_dict`` that fetches the agent
    bindings inline. Detail/create/update endpoints all need this exact
    shape; pulling it into a helper keeps the inline call sites short."""
    agents_map = await _agents_by_artifact_type(db, [spec.id])
    return _spec_to_dict(spec, agents=agents_map[spec.id], include_body=include_body)


def _validate_review_metadata(
    *,
    artifact_name: str,
    actions: dict[str, str | None],
    requires_review: bool,
    review_resolves_on: list[str] | tuple[str, ...],
) -> None:
    resolver_names = list(review_resolves_on)
    if requires_review and not resolver_names:
        raise HTTPException(
            status_code=400,
            detail=f"Artifact type '{artifact_name}' requires at least one review_resolves_on action.",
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


@router.get("/artifact-types", summary="List All Artifact Types", dependencies=[Depends(get_current_user)])
async def get_artifact_types():
    db = await get_database()
    specs = await list_artifacts(db=db)
    agents_map = await _agents_by_artifact_type(db, [s.id for s in specs])
    return [_spec_to_dict(s, agents=agents_map[s.id]) for s in specs]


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
    "/artifact-types/{id_or_name}",
    summary="Get Artifact Type",
    dependencies=[Depends(get_current_user)],
)
async def get_artifact_type_details(
    id_or_name: str = Path(..., description="Artifact id or name"),
):
    db = await get_database()
    spec = await get_artifact(db, id_or_name)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"Artifact type '{id_or_name}' not found")
    return await _spec_with_agents(db, spec, include_body=True)


@router.post("/artifact-types", summary="Create Tenant Artifact Type")
async def create_artifact_type(
    request: ArtifactTypeCreateRequest,
    current_user: Auth0User = Depends(get_current_user),
):
    await _require_artifact_type_admin(current_user)
    db = await get_database()
    if await get_artifact(db, request.name) is not None:
        raise HTTPException(status_code=409, detail=f"Artifact type '{request.name}' already exists.")
    _validate_review_metadata(
        artifact_name=request.name,
        actions=request.actions,
        requires_review=request.requires_review,
        review_resolves_on=request.review_resolves_on,
    )
    row = await db.create_db_artifact(
        name=request.name,
        description=request.description,
        body=request.body,
        label=request.label,
        icon=request.icon,
        default_status=request.default_status,
        streaming_status=request.streaming_status,
        actions=request.actions,
        requires_review=request.requires_review,
        review_resolves_on=request.review_resolves_on,
        supports_streaming=request.supports_streaming,
        display_mode=request.display_mode,
        summarizer_name=request.summarizer_name,
        created_by_user_id=current_user.auth0_user_id,
    )
    spec = await get_artifact(db, row["id"])
    if spec is None:
        raise HTTPException(status_code=500, detail="Created row not found")
    _invalidate_artifact_catalog_caches(current_user.tenant_name)
    return await _spec_with_agents(db, spec, include_body=True)


@router.put("/artifact-types/{id_or_name}", summary="Update Tenant Artifact Type")
async def update_artifact_type(
    request: ArtifactTypeUpdateRequest,
    id_or_name: str = Path(..., description="Artifact id or name"),
    current_user: Auth0User = Depends(get_current_user),
):
    await _require_artifact_type_admin(current_user)
    db = await get_database()
    spec = await get_artifact(db, id_or_name)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"Artifact type '{id_or_name}' not found.")
    _validate_review_metadata(
        artifact_name=spec.name,
        actions=request.actions if request.actions is not None else spec.actions,
        requires_review=request.requires_review if request.requires_review is not None else spec.requires_review,
        review_resolves_on=request.review_resolves_on
        if request.review_resolves_on is not None
        else spec.review_resolves_on,
    )
    row = await db.update_db_artifact(
        spec.id,
        description=request.description,
        body=request.body,
        label=request.label,
        icon=request.icon,
        default_status=request.default_status,
        streaming_status=request.streaming_status,
        actions=request.actions,
        requires_review=request.requires_review,
        review_resolves_on=request.review_resolves_on,
        supports_streaming=request.supports_streaming,
        display_mode=request.display_mode,
        summarizer_name=request.summarizer_name,
    )
    if not row:
        raise HTTPException(status_code=404, detail=f"Artifact type '{id_or_name}' not found.")
    _invalidate_artifact_catalog_caches(current_user.tenant_name)
    fresh = await get_artifact(db, spec.id)
    return await _spec_with_agents(db, fresh or spec, include_body=True)


@router.delete(
    "/artifact-types/{id_or_name}",
    summary="Delete Tenant Artifact Type",
    response_model=MessageResponse,
)
async def delete_artifact_type(
    id_or_name: str = Path(..., description="Artifact id or name"),
    current_user: Auth0User = Depends(get_current_user),
):
    await _require_artifact_type_admin(current_user)
    db = await get_database()
    spec = await get_artifact(db, id_or_name)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"Artifact type '{id_or_name}' not found.")
    await db.delete_db_artifact(spec.id)
    _invalidate_artifact_catalog_caches(current_user.tenant_name)
    return MessageResponse(message=f"Artifact type '{spec.name}' deleted.")


@router.get(
    "/agents/{id}/artifacts",
    summary="List Agent Artifacts",
    dependencies=[Depends(get_current_user)],
)
async def get_agent_artifacts(id: str = Path(..., description="The agent ID")):
    agent = await get_agent_by_id(id)
    specs = await agent.list_artifacts()
    db = await get_database()
    agents_map = await _agents_by_artifact_type(db, [s.id for s in specs])
    return [_spec_to_dict(s, agents=agents_map[s.id]) for s in specs]


@router.post(
    "/agents/{id}/artifacts/{artifact_id}",
    summary="Attach Artifact Type to Agent",
    response_model=MessageResponse,
)
async def attach_artifact_to_agent(
    id: str = Path(..., description="The agent ID"),
    artifact_id: str = Path(..., description="Artifact type ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    await _require_artifact_type_admin(current_user)
    await get_agent_by_id(id)
    db = await get_database()
    if await get_artifact(db, artifact_id) is None:
        raise HTTPException(status_code=404, detail=f"Artifact type '{artifact_id}' not found")
    await db.assign_artifact(id, artifact_id)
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
    current_user: Auth0User = Depends(get_current_user),
):
    await _require_artifact_type_admin(current_user)
    await get_agent_by_id(id)
    db = await get_database()
    removed = await db.unassign_artifact(id, artifact_id)
    if not removed:
        raise HTTPException(
            status_code=404,
            detail=f"Artifact type '{artifact_id}' not assigned to agent '{id}'",
        )
    _invalidate_artifact_catalog_caches(current_user.tenant_name)
    return MessageResponse(message=f"Artifact type '{artifact_id}' detached from agent '{id}'")
