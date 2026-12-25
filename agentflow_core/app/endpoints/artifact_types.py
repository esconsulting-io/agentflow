"""
Artifact Type API Endpoints (catalog, not instances).

Distinct from ``app/endpoints/artifacts.py``, which exposes operations on artifact INSTANCES (state, content,
actions). This module exposes the artifact TYPE catalog (the ``artifacts`` table): list, detail, create (directly or
from an authored draft), partial update (including catalog availability), and delete. Agent assignment
(``/agents/{agent_id}/artifact-types``) is built by ``agent_assignment_router``. Errors are ``ApiError`` bodies.

Artifact type *names* stay the canonical identifiers in artifact tags and the model's catalog; only the HTTP path
identifier is the row id.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
import re
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Request, Response, status
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StrictBool,
    ValidationError,
    model_validator,
)

from agentflow_core.agent_catalog.access import visible_agent_associations
from agentflow_core.agent_tool_requirements import RequiredResourceError, read_skill_dependency_graph
from agentflow_core.agents.new_agent_template import new_agent_default_artifact_type_ids
from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.artifacts.custom_artifact_service import (
    CustomArtifactDraftAuthoringDetailsError,
    CustomArtifactDraftInvalidError,
    CustomArtifactDraftNotFoundError,
    finalize_custom_artifact_draft,
)
from agentflow_core.app.authorization import authorize, resource_author, resource_writer
from agentflow_core.app.conversation_access import require_conversation_access
from agentflow_core.app.endpoints.agent_assignment_routes import (
    AgentAssignmentSpec,
    AgentIds,
    agent_assignment_router,
    allow_assignment_read,
)
from agentflow_core.app.endpoints.catalog_scope import (
    cached_catalog_scope_selection,
    catalog_write_error_boundary,
    get_catalog_principal,
)
from agentflow_core.app.endpoints.control_plane_permissions import has_artifact_scope_for_machine
from agentflow_core.app.endpoints.principal_guards import is_tenant_admin_principal
from agentflow_core.app.endpoints.resource_models import CatalogResourceBase, ResourceAgentRef
from agentflow_core.app.endpoints.scope_selection import principal_with_verified_scope, resolve_admin_scope_selection
from agentflow_core.app.endpoints.shared import (
    REQUEST_ID_LIST_MAX_ITEMS,
    invalidate_agent_resource_runtime_cache,
    invalidate_tenant_runtime_caches,
)
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.app.scope_headers import selected_scope_headers_present
from agentflow_core.artifacts import Artifact, get_artifact, get_event_actions, list_artifacts
from agentflow_core.artifacts.action_metadata import resolve_artifact_action_surface
from agentflow_core.artifacts.artifact_review_markers import artifact_review_marker_projection
from agentflow_core.artifacts.artifact_service import ARTIFACT_WRITE_ACCESS_LEVEL
from agentflow_core.artifacts.custom_artifact_prompt import build_custom_artifact_mdx_teaching_prompt
from agentflow_core.artifacts.custom_renderer import (
    CUSTOM_ARTIFACT_DRAFT_TYPE,
    CustomArtifactAuthoringContext,
    CustomArtifactDefinition,
)
from agentflow_core.artifacts.defaults import (
    get_artifact_runtime_config,
    is_llm_authored_artifact_type,
)
from agentflow_core.artifacts.history import ArtifactTypeRevisionConflict
from agentflow_core.artifacts.specs import MAX_ARTIFACT_SPEC_BODY_CHARS, artifact_spec_body_problem
from agentflow_core.artifacts.type_names import INTERNAL_ARTIFACT_TYPES
from agentflow_core.audit.catalog_audit_service import record_catalog_mutation
from agentflow_core.catalog_authoring.agent_catalog_store import (
    AgentCatalogStore,
    attach_agent_resource_with_required_tools,
)
from agentflow_core.catalog_authoring.content_catalog_store import ContentCatalogStore
from agentflow_core.catalog_exposure import is_artifact_exposed_in_catalog
from agentflow_core.catalog_scope_policy import (
    can_manage_catalog_owner,
    can_read_catalog_owner,
    selected_catalog_scope,
)
from agentflow_core.database._sqlstate import PG_UNIQUE_VIOLATION, sqlstate
from agentflow_core.database.agent_assignment_store import AgentAssignmentStore
from agentflow_core.database.artifact_read_store import ArtifactReadStore
from agentflow_core.database.base import AgentRef, ArtifactReviewMarkerProjection
from agentflow_core.database.catalog_assignment_reads import lock_artifact_type_row
from agentflow_core.database.catalog_locks import RESOURCE_DEPENDENCY_EDIT_LOCK, acquire_locks
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_stream_notifications import notify_conversation_streams_changed
from agentflow_core.database.errors import AgentsNotFoundError, ConstraintViolation
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.database.session import DbSession
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.runtime_partition import (
    bound_scope_partition,
    current_runtime_scope_partition,
    selected_scope_partition,
)
from agentflow_core.icons.contracts import IconSelection
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.plugins.catalog_scope import catalog_owner_path
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.prompts.block_registry import invalidate_tenant_prompt_block_cache
from agentflow_core.runtime_resources.dependencies import ResourceGraph, required_resource_names
from agentflow_core.streaming.artifact_parsers import invalidate_tenant_artifact_type_cache
from agentflow_core.tool_catalog import ARTIFACT_LOADER_TOOL_NAME
from agentflow_core.utils.db_session import session_scope, write_scope

router = APIRouter(
    tags=["artifact-types"], dependencies=[Depends(catalog_write_error_boundary), Depends(get_catalog_principal)]
)

_ARTIFACT_TYPE_ADMIN_MESSAGE = "Tenant admin permission required for artifact type changes."

# Snake-case (not kebab like skills): artifact names double as XML tag names the LLM emits (<my_type>...</my_type>)
# and as keys for the Python summarizer registry. Underscores keep both uses clean.
_ARTIFACT_NAME_PATTERN = r"^[a-z_][a-z0-9_]*$"
_ACTION_NAME_PATTERN = r"^[a-z0-9_]+$"
ArtifactDisplayMode = Literal["panel", "inline"]
ArtifactAutoOpen = Literal["never", "on_start", "on_progress", "on_output", "on_complete"]

CurrentUser = Annotated[AuthenticatedPrincipal, Depends(get_current_user)]
_ARTIFACT_TYPE_WRITER = resource_writer("artifacts:write", "artifacts:admin", "artifacts:*")
ARTIFACT_TYPE_ASSIGNMENT_WRITE_GATE = authorize(
    resource_author("artifacts:write", "artifacts:admin", "artifacts:*"),
    detail="A signed-in user is required to change an agent's artifact types.",
)
ArtifactTypeIdPath = Annotated[UUID, Path(description="The artifact type id")]


def _invalidate_artifact_catalog_caches(tenant_name: str) -> None:
    """Drop the streaming-type parser cache and the prompt block cache behind ``<available_artifacts>``."""
    invalidate_tenant_artifact_type_cache(tenant_name)
    invalidate_tenant_prompt_block_cache(tenant_name)


class ArtifactTypeDocument(BaseModel):
    """Portable custom type definition accepted by catalog creation."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64, pattern=_ARTIFACT_NAME_PATTERN)
    description: str = Field(min_length=1, max_length=1024, pattern=r"\S")
    # The tag contract load_artifact_spec serves whole; required unless an MDX definition generates it.
    body: str | None = Field(default=None, min_length=1, max_length=MAX_ARTIFACT_SPEC_BODY_CHARS, pattern=r"\S")
    label: str = Field(min_length=1, max_length=255, pattern=r"\S")
    icon: IconSelection = Field(default="sparkles", min_length=1, max_length=100)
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


class ArtifactTypeCreateRequest(ArtifactTypeDocument):
    agent_ids: AgentIds = Field(default_factory=list, max_length=REQUEST_ID_LIST_MAX_ITEMS)


class ArtifactTypeFromDraftRequest(BaseModel):
    """Save an authored custom artifact draft as a catalog type."""

    model_config = ConfigDict(extra="forbid")

    draft_id: str = Field(min_length=1, max_length=255, description="Artifact draft instance id")
    authoring_context: CustomArtifactAuthoringContext | None = Field(
        default=None, description="Explicit replacement for the draft's authoring details"
    )
    agent_ids: AgentIds = Field(default_factory=list, max_length=REQUEST_ID_LIST_MAX_ITEMS)


_DEFINITION_FIELDS = frozenset(
    {
        "description",
        "body",
        "label",
        "icon",
        "default_status",
        "in_progress_status",
        "actions",
        "requires_review",
        "review_resolves_on",
        "supports_streaming",
        "display_mode",
        "summarizer_name",
        "mdx_source",
        "example_data",
    }
)


class ArtifactTypeUpdateRequest(BaseModel):
    """Partial update. System artifact types accept only ``available``."""

    model_config = ConfigDict(extra="forbid")

    description: str | None = Field(default=None, min_length=1, max_length=1024, pattern=r"\S")
    body: str | None = Field(default=None, min_length=1, max_length=MAX_ARTIFACT_SPEC_BODY_CHARS, pattern=r"\S")
    label: str | None = Field(default=None, min_length=1, max_length=255, pattern=r"\S")
    icon: IconSelection | None = Field(default=None, min_length=1, max_length=100)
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
    available: StrictBool | None = None
    expected_revision: int | None = Field(default=None, strict=True, ge=1, le=2_147_483_647)

    @model_validator(mode="after")
    def _require_a_change(self) -> ArtifactTypeUpdateRequest:
        if not self.definition_fields and self.available is None:
            raise ValueError("At least one artifact type field change must be provided")
        return self

    @property
    def definition_fields(self) -> set[str]:
        """The requested fields besides ``available``."""
        return self.model_fields_set & _DEFINITION_FIELDS


class _ArtifactTypeFields(CatalogResourceBase):
    """Catalog metadata plus everything a client needs to render saved artifacts of this type."""

    owner_scope: ScopeRef | None
    revision: int
    archived: bool = Field(
        description="True only for a deleted type listed with include_archived=true, so saved artifacts still render."
    )
    label: str
    inline_title: str
    icon: str
    default_status: str
    in_progress_status: str
    actions: dict[str, str | None] = Field(description="Stored state-transition actions (the editable definition).")
    action_names: list[str]
    action_metadata: dict[str, dict[str, JsonValue]]
    state_actions: dict[str, str | None]
    event_actions: list[str]
    backend_actions: list[str]
    requires_review: bool
    review_resolves_on: list[str]
    supports_streaming: bool
    display_mode: ArtifactDisplayMode
    auto_open: ArtifactAutoOpen
    stream_progress: bool
    stream_result: bool
    summarizer_name: str | None
    has_custom_renderer: bool
    mdx_source: str | None
    example_data: dict[str, JsonValue] | None
    required_tools: list[str]
    required_skills: list[str]
    llm_authored: bool


class ArtifactTypeSummary(_ArtifactTypeFields):
    """A catalog row."""


class ArtifactTypeDetail(_ArtifactTypeFields):
    """A catalog row plus its teaching prompt body."""

    body: str


def _permission_denied() -> ApiError:
    return ApiError(status.HTTP_403_FORBIDDEN, ErrorCode.ARTIFACT_TYPE_ADMIN_REQUIRED, _ARTIFACT_TYPE_ADMIN_MESSAGE)


async def _is_artifact_type_writer(current_user: AuthenticatedPrincipal) -> bool:
    return has_artifact_scope_for_machine(current_user, "artifacts:write") and await is_tenant_admin_principal(
        current_user, detail=_ARTIFACT_TYPE_ADMIN_MESSAGE
    )


async def _require_artifact_type_write(current_user: AuthenticatedPrincipal) -> None:
    """Tenant-admin write gate for definitions, catalog availability, and agent assignments."""
    if not await _is_artifact_type_writer(current_user):
        raise _permission_denied()


def _artifact_type_not_found(artifact_type_id: UUID | str) -> ApiError:
    return ApiError(
        status.HTTP_404_NOT_FOUND,
        ErrorCode.ARTIFACT_TYPE_NOT_FOUND,
        f"Artifact type '{artifact_type_id}' not found.",
        {"artifact_type_id": str(artifact_type_id)},
    )


def _invalid(message: str) -> ApiError:
    return ApiError(status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorCode.ARTIFACT_TYPE_INVALID, message)


def _not_editable(message: str) -> ApiError:
    return ApiError(status.HTTP_409_CONFLICT, ErrorCode.ARTIFACT_TYPE_NOT_EDITABLE, message)


async def _require_artifact_type(
    db: PostgreSQLSessionPool, artifact_type_id: UUID, *, session: DbSession | None = None
) -> Artifact:
    """A catalog-exposed artifact type, available or not."""
    spec = await get_artifact(db, str(artifact_type_id), include_unavailable=True, session=session)
    if spec is None or not is_artifact_exposed_in_catalog(spec.name):
        raise _artifact_type_not_found(artifact_type_id)
    return spec


def _is_custom(spec: Artifact) -> bool:
    return bool(spec.created_by_user_id)


def _guard_editable_definition(spec: Artifact) -> None:
    if not _is_custom(spec):
        raise _not_editable(f"Artifact type '{spec.name}' is a system artifact type; only its availability can change.")
    if not can_manage_catalog_owner(spec.owner_scope):
        raise ApiError(
            status.HTTP_403_FORBIDDEN,
            ErrorCode.ARTIFACT_TYPE_SCOPE_MISMATCH,
            "Artifact type definition can only be edited at its creation scope.",
        )


def _require_loadable_spec_body(body: str) -> None:
    problem = artifact_spec_body_problem(body)
    if problem is not None:
        raise _invalid(f"Artifact type teaching body {problem}.")


def _validate_review_metadata(
    *,
    artifact_name: str,
    actions: dict[str, str | None],
    requires_review: bool,
    review_resolves_on: list[str] | tuple[str, ...],
) -> None:
    malformed_actions = sorted(name for name in actions if re.fullmatch(_ACTION_NAME_PATTERN, name) is None)
    if malformed_actions:
        raise _invalid(
            f"Artifact type '{artifact_name}' actions entries must match {_ACTION_NAME_PATTERN}: "
            f"{', '.join(malformed_actions)}"
        )
    resolver_names = list(review_resolves_on)
    if requires_review and not resolver_names:
        raise _invalid(f"Artifact type '{artifact_name}' requires at least one review_resolves_on action.")
    if not requires_review and resolver_names:
        raise _invalid(
            f"Artifact type '{artifact_name}' cannot declare review_resolves_on unless requires_review is true."
        )
    malformed_resolvers = sorted(
        name for name in set(resolver_names) if re.fullmatch(_ACTION_NAME_PATTERN, name) is None
    )
    if malformed_resolvers:
        raise _invalid(
            f"Artifact type '{artifact_name}' review_resolves_on entries must match {_ACTION_NAME_PATTERN}: "
            f"{', '.join(malformed_resolvers)}"
        )
    unknown_resolvers = sorted(set(resolver_names) - (set(actions) | set(get_event_actions(artifact_name))))
    if unknown_resolvers:
        raise _invalid(
            f"Artifact type '{artifact_name}' review_resolves_on entries must also be declared in actions: "
            f"{', '.join(unknown_resolvers)}"
        )


def _validate_mdx_definition(
    *, mdx_source: str | None, example_data: dict[str, JsonValue] | None
) -> CustomArtifactDefinition:
    if mdx_source is None or example_data is None:
        raise _invalid("mdx_source and example_data must be provided together.")
    try:
        return CustomArtifactDefinition.model_validate(
            {"mdx": {"source": mdx_source, "catalog_id": "basic"}, "example_data": example_data}
        )
    except (ValidationError, ValueError) as exc:
        raise _invalid(f"Invalid custom artifact definition: {exc}") from exc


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
        raise _invalid(f"Custom MDX artifact fields are catalog-managed: {', '.join(sorted(incompatible))}.")


def _can_edit(spec: Artifact, *, can_write: bool) -> bool:
    return can_write and spec.is_active and _is_custom(spec) and can_manage_catalog_owner(spec.owner_scope)


async def _can_write_custom_types(current_user: AuthenticatedPrincipal, specs: Sequence[Artifact]) -> bool:
    """Whether the caller may write, asked only when some listed type is custom."""
    return any(_is_custom(spec) for spec in specs) and await _is_artifact_type_writer(current_user)


def _field_values(
    spec: Artifact, *, agents: list[AgentRef], resource_graph: ResourceGraph, can_write: bool
) -> dict[str, Any]:
    runtime_config = get_artifact_runtime_config(spec)
    action_surface = resolve_artifact_action_surface(spec.name, spec.actions)
    llm_authored = is_llm_authored_artifact_type(spec.name)
    return {
        "id": spec.id,
        "name": spec.name,
        "description": spec.description,
        "source": "custom" if _is_custom(spec) else "system",
        "available": spec.available,
        "editable": _can_edit(spec, can_write=can_write),
        "default_for_new_agent": spec.id in new_agent_default_artifact_type_ids(),
        "agents": [ResourceAgentRef(id=agent.id, name=agent.name) for agent in agents],
        "created_at": spec.created_at,
        "updated_at": spec.updated_at,
        "owner_scope": spec.owner_scope,
        "revision": spec.revision,
        "archived": not spec.is_active,
        "label": spec.label,
        "inline_title": spec.inline_title,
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
        "has_custom_renderer": bool(spec.mdx_source),
        "mdx_source": spec.mdx_source,
        "example_data": spec.example_data,
        "required_tools": sorted(
            set(required_resource_names("artifact", spec.name, "tool", graph=resource_graph))
            | ({ARTIFACT_LOADER_TOOL_NAME} if llm_authored else set())
        ),
        "required_skills": required_resource_names("artifact", spec.name, "skill", graph=resource_graph),
        "llm_authored": llm_authored,
    }


def _one_definition_per_name(specs: list[Artifact]) -> list[Artifact]:
    """One definition per type name, as saved artifacts reference types by name.

    Prefer the active definition, then the most recently updated archived one.
    """

    def priority(spec: Artifact) -> tuple[bool, str, str]:
        return spec.is_active, spec.updated_at.isoformat() if spec.updated_at is not None else "", spec.id

    chosen: dict[str, Artifact] = {}
    for spec in specs:
        if spec.name not in chosen or priority(spec) > priority(chosen[spec.name]):
            chosen[spec.name] = spec
    return sorted(chosen.values(), key=lambda spec: spec.name)


# Artifact types are a tenant configuration catalog; the cap bounds the response, not today's catalogs.
ARTIFACT_TYPE_LIST_LIMIT = 200


async def _load_summaries(
    db: PostgreSQLSessionPool,
    *,
    current_user: AuthenticatedPrincipal,
    agent_id: str | None = None,
    include_unavailable: bool,
    include_archived: bool = False,
    name: str | None = None,
    limit: int | None = None,
    session: DbSession | None = None,
) -> list[ArtifactTypeSummary]:
    """Catalog or agent-assigned summaries with their visible agents, in one session; at most ``limit`` types."""
    async with session_scope(db, session) as scoped:
        specs = await list_artifacts(
            db=db,
            agent_id=agent_id,
            include_unavailable=include_unavailable,
            include_archived=include_archived,
            include_body=False,
            names=None if name is None else [name],
            session=scoped,
        )
        specs = [spec for spec in specs if is_artifact_exposed_in_catalog(spec.name)]
        if include_archived:
            specs = _one_definition_per_name(specs)
        if limit is not None:
            # Capped after the catalog-exposure and one-per-name filters, before the per-type agent reads.
            specs = specs[:limit]
        agents_by_type = visible_agent_associations(
            await AgentAssignmentStore(db).get_agent_refs_by_artifact([spec.id for spec in specs], session=scoped),
            principal=current_user,
        )
        resource_graph = await read_skill_dependency_graph(scoped)
    can_write = await _can_write_custom_types(current_user, specs)
    return [
        ArtifactTypeSummary(
            **_field_values(spec, agents=agents_by_type[spec.id], resource_graph=resource_graph, can_write=can_write)
        )
        for spec in specs
    ]


async def _detail(
    db: PostgreSQLSessionPool,
    spec: Artifact,
    *,
    current_user: AuthenticatedPrincipal,
    can_write: bool,
    session: DbSession | None = None,
) -> ArtifactTypeDetail:
    async with session_scope(db, session) as scoped:
        agents = visible_agent_associations(
            await AgentAssignmentStore(db).get_agent_refs_by_artifact([spec.id], session=scoped), principal=current_user
        )[spec.id]
        resource_graph = await read_skill_dependency_graph(scoped)
    return ArtifactTypeDetail(
        **_field_values(spec, agents=agents, resource_graph=resource_graph, can_write=can_write), body=spec.body
    )


async def _written_detail(
    db: PostgreSQLSessionPool, artifact_type_id: str, *, current_user: AuthenticatedPrincipal
) -> ArtifactTypeDetail:
    """Detail of a type the caller (a writer) just wrote."""
    spec = await get_artifact(db, artifact_type_id, include_unavailable=True)
    if spec is None:
        raise RuntimeError(f"Artifact type '{artifact_type_id}' disappeared after a committed write")
    return await _detail(db, spec, current_user=current_user, can_write=True)


def _agents_not_found(exc: AgentsNotFoundError) -> ApiError:
    return ApiError(
        status.HTTP_404_NOT_FOUND,
        ErrorCode.AGENT_NOT_FOUND,
        f"Agents not found: {', '.join(exc.agent_ids)}.",
        {"agent_ids": list(exc.agent_ids)},
    )


@router.get(
    "/artifact-types",
    summary="List artifact types",
    response_model=list[ArtifactTypeSummary],
    responses=api_error_responses(403),
)
async def list_artifact_types(
    current_user: CurrentUser,
    include_unavailable: Annotated[bool, Query(description="Include unavailable artifact types")] = False,
    include_archived: Annotated[
        bool,
        Query(
            description=(
                "Also list deleted types (archived: true), one definition per name, so saved artifacts still render. "
                "Read-only: archived types cannot be read by id, edited, or assigned."
            )
        ),
    ] = False,
    name: Annotated[
        str | None,
        Query(description="Only the artifact type with this exact name", max_length=64, pattern=_ARTIFACT_NAME_PATTERN),
    ] = None,
    limit: Annotated[
        int, Query(ge=1, le=ARTIFACT_TYPE_LIST_LIMIT, description="Most artifact types to return")
    ] = ARTIFACT_TYPE_LIST_LIMIT,
) -> list[ArtifactTypeSummary]:
    # Unavailable and archived types stay readable to every caller: they gate new use, not rendering saved artifacts.
    return await _load_summaries(
        await get_database(),
        current_user=current_user,
        include_unavailable=include_unavailable,
        include_archived=include_archived,
        name=name,
        limit=limit,
    )


@router.get(
    "/artifact-types/{artifact_type_id}",
    summary="Get an artifact type",
    response_model=ArtifactTypeDetail,
    responses=api_error_responses(404),
)
async def get_artifact_type(artifact_type_id: ArtifactTypeIdPath, current_user: CurrentUser) -> ArtifactTypeDetail:
    db = await get_database()
    spec = await _require_artifact_type(db, artifact_type_id)
    return await _detail(
        db, spec, current_user=current_user, can_write=await _can_write_custom_types(current_user, [spec])
    )


@router.get(
    "/artifact-types/{artifact_type_id}/export",
    summary="Export a portable custom artifact type",
    response_model=ArtifactTypeDocument,
    responses=api_error_responses(404, 409),
)
async def export_artifact_type(
    artifact_type_id: ArtifactTypeIdPath, _current_user: CurrentUser
) -> ArtifactTypeDocument:
    """Re-creation derives MDX teaching instructions and applies the destination's ownership policy."""
    spec = await _require_artifact_type(await get_database(), artifact_type_id)
    if not _is_custom(spec):
        raise ApiError(
            409, ErrorCode.ARTIFACT_TYPE_NOT_PORTABLE, "Only authored tag and A2MDX definitions can be exported."
        )
    values = {field: getattr(spec, field) for field in ArtifactTypeDocument.model_fields}
    if spec.mdx_source is not None:
        values.pop("body")
    return ArtifactTypeDocument.model_validate(values)


@router.post(
    "/artifact-types",
    summary="Create an artifact type",
    status_code=status.HTTP_201_CREATED,
    response_model=ArtifactTypeDetail,
    responses=api_error_responses(403, 404, 409, 422, 503),
    dependencies=[authorize(_ARTIFACT_TYPE_WRITER, detail=_ARTIFACT_TYPE_ADMIN_MESSAGE)],
)
async def create_artifact_type(request: ArtifactTypeCreateRequest, current_user: CurrentUser) -> ArtifactTypeDetail:
    """Create a custom artifact type and assign it to ``agent_ids`` atomically: an unknown agent writes nothing."""
    await _require_artifact_type_write(current_user)
    owner_path = catalog_owner_path(selected_catalog_scope())
    if not is_artifact_exposed_in_catalog(request.name) or request.name in INTERNAL_ARTIFACT_TYPES:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.ARTIFACT_TYPE_NAME_TAKEN,
            f"Artifact type name '{request.name}' is reserved.",
        )
    db = await get_database()
    if await get_artifact(db, request.name, include_unavailable=True) is not None:
        raise _name_taken(request.name)
    _validate_review_metadata(
        artifact_name=request.name,
        actions=request.actions,
        requires_review=request.requires_review,
        review_resolves_on=request.review_resolves_on,
    )
    definition: CustomArtifactDefinition | None = None
    if request.mdx_source is not None or request.example_data is not None:
        _reject_incompatible_mdx_create_fields(request)
        definition = _validate_mdx_definition(mdx_source=request.mdx_source, example_data=request.example_data)
        body = build_custom_artifact_mdx_teaching_prompt(
            name=request.name,
            label=request.label,
            description=request.description,
            example_data=dict(definition.example_data),
            mdx_source=definition.mdx.source,
        )
    elif request.body is None:
        raise _invalid("body is required: it is the tag contract load_artifact_spec serves before the type is emitted.")
    else:
        body = request.body
    _require_loadable_spec_body(body)
    try:
        async with write_scope(db, None) as session:
            row = await ContentCatalogStore(db).create_db_artifact(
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
                owner_scope=owner_path[-1] if owner_path else None,
                available=True,
                agent_ids=request.agent_ids,
                session=session,
            )
            await record_catalog_mutation(
                session,
                current_user,
                action="artifact_type.create",
                kind="artifact_type",
                resource_id=row["id"],
                before=None,
                after={**row, "agent_ids": list(request.agent_ids)},
            )
    except AgentsNotFoundError as exc:
        raise _agents_not_found(exc) from exc
    except ConstraintViolation as exc:
        if sqlstate(exc) != PG_UNIQUE_VIOLATION:
            raise
        raise _name_taken(request.name) from exc
    _invalidate_artifact_catalog_caches(current_user.tenant_name)
    if request.agent_ids:
        await invalidate_tenant_runtime_caches(tools=True, operation="artifact type creation")
    return await _written_detail(db, row["id"], current_user=current_user)


def _name_taken(name: str) -> ApiError:
    return ApiError(
        status.HTTP_409_CONFLICT, ErrorCode.ARTIFACT_TYPE_NAME_TAKEN, f"Artifact type '{name}' already exists."
    )


@router.post(
    "/artifact-types/from-draft",
    summary="Create an artifact type from an authored draft",
    status_code=status.HTTP_201_CREATED,
    response_model=ArtifactTypeDetail,
    responses=api_error_responses(403, 404, 409, 422, 503),
    dependencies=[authorize(_ARTIFACT_TYPE_WRITER, detail=_ARTIFACT_TYPE_ADMIN_MESSAGE)],
)
async def create_artifact_type_from_draft(
    request: ArtifactTypeFromDraftRequest, current_user: CurrentUser, http_request: Request
) -> ArtifactTypeDetail:
    """Save a custom artifact draft as a catalog type, assigning it to ``agent_ids`` in the same transaction.

    Saving an already-saved draft returns its type unchanged (``agent_ids`` apply to the first save only).
    """
    selection = cached_catalog_scope_selection(http_request, current_user)
    if selection is None and selected_scope_headers_present(http_request):
        selection = await resolve_admin_scope_selection(http_request, current_user, scope_label="Artifact creation")
    creation_scope_path = tuple(segment.ref for segment in selection[1].segments) if selection is not None else ()
    db = await get_database()
    draft = await ArtifactReadStore(db).get_artifact(request.draft_id)
    if draft is None or draft.artifact_type != CUSTOM_ARTIFACT_DRAFT_TYPE:
        raise _draft_not_found(request.draft_id)
    partition = (
        selected_scope_partition(
            principal_with_verified_scope(current_user, provider_id=selection[0], scope_path=selection[1])
        )
        if selection is not None
        else current_runtime_scope_partition()
    )
    with bound_scope_partition(partition):
        await require_conversation_access(
            draft.conversation_id, current_user.user_id, required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL
        )
        try:
            artifact_type_id = await finalize_custom_artifact_draft(
                request.draft_id,
                user_id=current_user.user_id,
                principal=current_user,
                authoring_context=request.authoring_context,
                creation_scope_path=creation_scope_path,
                agent_ids=request.agent_ids,
            )
        except CustomArtifactDraftNotFoundError as exc:
            raise _draft_not_found(request.draft_id) from exc
        except AgentsNotFoundError as exc:
            raise _agents_not_found(exc) from exc
        except CustomArtifactDraftAuthoringDetailsError as exc:
            raise ApiError(
                status.HTTP_409_CONFLICT,
                ErrorCode.ARTIFACT_TYPE_AUTHORING_DETAILS_INVALID,
                str(exc),
                {"authoring_context": exc.authoring_context},
            ) from exc
        except CustomArtifactDraftInvalidError as exc:
            raise ApiError(status.HTTP_409_CONFLICT, ErrorCode.ARTIFACT_TYPE_DRAFT_INVALID, str(exc)) from exc
    _invalidate_artifact_catalog_caches(current_user.tenant_name)
    if request.agent_ids:
        await invalidate_tenant_runtime_caches(tools=True, operation="artifact type creation")
    return await _written_detail(db, str(artifact_type_id), current_user=current_user)


def _draft_not_found(draft_id: str) -> ApiError:
    return ApiError(
        status.HTTP_404_NOT_FOUND,
        ErrorCode.ARTIFACT_TYPE_DRAFT_NOT_FOUND,
        "Artifact draft not found.",
        {"draft_id": draft_id},
    )


def _definition_updates(spec: Artifact, request: ArtifactTypeUpdateRequest) -> dict[str, Any]:
    """Validated column updates for a custom type's definition fields."""
    is_mdx_renderer = spec.mdx_source is not None
    fields = request.definition_fields
    if is_mdx_renderer and fields - {"label", "description", "display_mode", "mdx_source", "example_data"}:
        raise _not_editable(
            "Custom MDX artifacts allow only label, description, display_mode, mdx_source, and example_data updates."
        )
    if not is_mdx_renderer and fields & {"mdx_source", "example_data"}:
        raise _not_editable("An existing artifact type cannot be converted to an MDX renderer in place.")
    next_requires_review = request.requires_review if request.requires_review is not None else spec.requires_review
    if request.review_resolves_on is not None:
        next_review_resolves_on: Sequence[str] = request.review_resolves_on
        review_resolves_on_update: list[str] | None = request.review_resolves_on
    elif request.requires_review is False:
        next_review_resolves_on, review_resolves_on_update = [], []
    else:
        next_review_resolves_on, review_resolves_on_update = spec.review_resolves_on, None
    _validate_review_metadata(
        artifact_name=spec.name,
        actions=request.actions if request.actions is not None else spec.actions,
        requires_review=next_requires_review,
        review_resolves_on=list(next_review_resolves_on),
    )
    body_update = request.body
    mdx_source_update: str | None = None
    example_data_update: dict[str, JsonValue] | None = None
    if is_mdx_renderer:
        definition = _validate_mdx_definition(
            mdx_source=request.mdx_source if "mdx_source" in fields else spec.mdx_source,
            example_data=request.example_data if "example_data" in fields else spec.example_data,
        )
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
    return {
        "description": request.description,
        "body": body_update,
        "label": request.label,
        "icon": request.icon,
        "default_status": request.default_status,
        "in_progress_status": request.in_progress_status,
        "actions": request.actions,
        "requires_review": request.requires_review,
        "review_resolves_on": review_resolves_on_update,
        "supports_streaming": False if is_mdx_renderer else request.supports_streaming,
        "display_mode": request.display_mode,
        "summarizer_name": request.summarizer_name,
        "mdx_source": mdx_source_update,
        "example_data": example_data_update,
    }


_REVIEW_PROJECTION_FIELDS = frozenset({"requires_review", "review_resolves_on", "label", "summarizer_name"})


def _review_marker_projection_factory(
    spec: Artifact, request: ArtifactTypeUpdateRequest
) -> Callable[[dict[str, Any]], ArtifactReviewMarkerProjection] | None:
    if not request.definition_fields & _REVIEW_PROJECTION_FIELDS:
        return None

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

    return _projection_from_updated_row


@router.patch(
    "/artifact-types/{artifact_type_id}",
    summary="Update an artifact type",
    response_model=ArtifactTypeDetail,
    responses=api_error_responses(403, 404, 409, 422),
    dependencies=[authorize(_ARTIFACT_TYPE_WRITER, detail=_ARTIFACT_TYPE_ADMIN_MESSAGE)],
)
async def update_artifact_type(
    request: ArtifactTypeUpdateRequest, artifact_type_id: ArtifactTypeIdPath, current_user: CurrentUser
) -> ArtifactTypeDetail:
    """Atomically update a type's definition and catalog availability."""
    return await _update_artifact_type(request, artifact_type_id, current_user)


async def _update_artifact_type(
    request: ArtifactTypeUpdateRequest,
    artifact_type_id: UUID,
    current_user: AuthenticatedPrincipal,
    *,
    restored_from_revision: int | None = None,
    clear_summarizer_name: bool = False,
    restored_body: str | None = None,
) -> ArtifactTypeDetail:
    await _require_artifact_type_write(current_user)
    db = await get_database()
    spec = await _require_artifact_type(db, artifact_type_id)
    definition_updates: dict[str, Any] = {}
    if request.definition_fields:
        _guard_editable_definition(spec)
        definition_updates = _definition_updates(spec, request)
        if restored_body is not None:
            _require_loadable_spec_body(restored_body)
            definition_updates["body"] = restored_body
    # Boundary: stream notifications and cache invalidation below follow this function's own commit.
    async with write_scope(db, None) as session:
        # Availability writers take this lock before catalog/agent row locks.
        if request.available is not None:
            await acquire_locks(session, [RESOURCE_DEPENDENCY_EDIT_LOCK])
        await lock_artifact_type_row(session, spec.id)
        before = await ContentCatalogStore(db).get_db_artifact(id=spec.id, include_unavailable=True, session=session)
        try:
            row, changed_conversations = await ContentCatalogStore(db).update_artifact_type_in_session(
                session,
                spec.id,
                spec.name,
                _review_marker_projection_factory(spec, request),
                available=request.available,
                expected_revision=request.expected_revision if request.expected_revision is not None else spec.revision,
                actor_user_id=current_user.user_id,
                clear_summarizer_name=clear_summarizer_name,
                **definition_updates,
            )
        except ArtifactTypeRevisionConflict as exc:
            raise ApiError(
                409,
                ErrorCode.ARTIFACT_TYPE_REVISION_CONFLICT,
                "The artifact type changed. Reload before saving.",
                {"current_revision": exc.current_revision},
            ) from exc
        if row is None:
            raise _artifact_type_not_found(artifact_type_id)
        await record_catalog_mutation(
            session,
            current_user,
            action="artifact_type.restore" if restored_from_revision is not None else "artifact_type.update",
            kind="artifact_type",
            resource_id=spec.id,
            before=before,
            after=row,
            restored_from_revision=restored_from_revision,
        )
    await notify_conversation_streams_changed(changed_conversations)
    _invalidate_artifact_catalog_caches(current_user.tenant_name)
    if request.available is not None:
        await invalidate_tenant_runtime_caches(tools=True, operation="artifact type availability update")
    return await _written_detail(db, spec.id, current_user=current_user)


@router.delete(
    "/artifact-types/{artifact_type_id}",
    summary="Delete an artifact type",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses=api_error_responses(403, 404, 409),
    dependencies=[authorize(_ARTIFACT_TYPE_WRITER, detail=_ARTIFACT_TYPE_ADMIN_MESSAGE)],
)
async def delete_artifact_type(artifact_type_id: ArtifactTypeIdPath, current_user: CurrentUser) -> Response:
    """Delete a custom artifact type. Saved artifacts keep their content; the type leaves the catalog."""
    await _require_artifact_type_write(current_user)
    db = await get_database()
    spec = await _require_artifact_type(db, artifact_type_id)
    _guard_editable_definition(spec)
    async with write_scope(db, None) as session:
        before = await ContentCatalogStore(db).get_db_artifact(id=spec.id, include_unavailable=True, session=session)
        archived, changed_conversations = await ContentCatalogStore(db).archive_artifact_type_in_session(
            session, spec.id, spec.name
        )
        if not archived:
            raise _artifact_type_not_found(artifact_type_id)
        await record_catalog_mutation(
            session,
            current_user,
            action="artifact_type.archive",
            kind="artifact_type",
            resource_id=spec.id,
            before=before,
            after=None,
        )
    await notify_conversation_streams_changed(changed_conversations)
    _invalidate_artifact_catalog_caches(current_user.tenant_name)
    await invalidate_tenant_runtime_caches(tools=True, operation="artifact type deletion")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _list_agent_artifact_types(
    agent: AgentRef, current_user: AuthenticatedPrincipal, include_unavailable: bool, session: DbSession
) -> list[ArtifactTypeSummary]:
    return await _load_summaries(
        await get_database(),
        current_user=current_user,
        agent_id=agent.id,
        include_unavailable=include_unavailable,
        session=session,
    )


def _assignment_conflict(exc: Exception) -> ApiError:
    return ApiError(status.HTTP_409_CONFLICT, ErrorCode.ARTIFACT_TYPE_ASSIGNMENT_CONFLICT, str(exc))


async def _require_assignable_artifact_type(
    db: PostgreSQLSessionPool, artifact_type_id: UUID, current_user: AuthenticatedPrincipal
) -> Artifact:
    """An artifact type the caller can see at its selected catalog scope, available or not."""
    spec = await _require_artifact_type(db, artifact_type_id)
    if not can_read_catalog_owner(spec.owner_scope, current_user):
        raise _artifact_type_not_found(artifact_type_id)
    return spec


async def _assign_artifact_type(
    agent: AgentRef, artifact_type_id: UUID, current_user: AuthenticatedPrincipal
) -> ArtifactTypeSummary:
    db = await get_database()
    spec = await _require_assignable_artifact_type(db, artifact_type_id, current_user)
    if not spec.available:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.ARTIFACT_TYPE_UNAVAILABLE,
            f"Artifact type '{spec.name}' is unavailable and cannot be assigned to an agent.",
        )
    try:
        async with write_scope(db, None) as session:
            await attach_agent_resource_with_required_tools(
                db, agent.id, resource_type="artifact", resource_id=spec.id, session=session
            )
            await record_catalog_mutation(
                session,
                current_user,
                action="artifact_type.assign",
                kind="artifact_type",
                resource_id=spec.id,
                before=None,
                after={"name": spec.name, "agent_ids": [agent.id]},
            )
    except ValueError as exc:
        raise _assignment_conflict(exc) from exc
    await invalidate_agent_resource_runtime_cache(agent.id, tools=True, operation="artifact type assignment")
    _invalidate_artifact_catalog_caches(current_user.tenant_name)
    async with session_scope(db, None) as session:
        agents = visible_agent_associations(
            await AgentAssignmentStore(db).get_agent_refs_by_artifact([spec.id], session=session),
            principal=current_user,
        )[spec.id]
        resource_graph = await read_skill_dependency_graph(session)
    return ArtifactTypeSummary(
        **_field_values(
            spec,
            agents=agents,
            resource_graph=resource_graph,
            can_write=await _is_artifact_type_writer(current_user),
        )
    )


async def _unassign_artifact_type(
    agent: AgentRef, artifact_type_id: UUID, current_user: AuthenticatedPrincipal
) -> None:
    db = await get_database()
    spec = await _require_assignable_artifact_type(db, artifact_type_id, current_user)
    try:
        async with write_scope(db, None) as session:
            removed = await AgentCatalogStore(db).unassign_artifact(agent.id, spec.id, session=session)
            if removed:
                await record_catalog_mutation(
                    session,
                    current_user,
                    action="artifact_type.unassign",
                    kind="artifact_type",
                    resource_id=spec.id,
                    before={"name": spec.name, "agent_ids": [agent.id]},
                    after=None,
                )
    except RequiredResourceError as exc:
        raise _assignment_conflict(exc) from exc
    if removed:
        await invalidate_agent_resource_runtime_cache(agent.id, tools=False, operation="artifact type unassignment")
        _invalidate_artifact_catalog_caches(current_user.tenant_name)


ARTIFACT_TYPE_ASSIGNMENTS = AgentAssignmentSpec(
    segment="artifact-types",
    id_param="artifact_type_id",
    id_type=UUID,
    response_model=ArtifactTypeSummary,
    authorize_read=allow_assignment_read,
    write_policy=ARTIFACT_TYPE_ASSIGNMENT_WRITE_GATE,
    list_assigned=_list_agent_artifact_types,
    assign=_assign_artifact_type,
    unassign=_unassign_artifact_type,
)
router.include_router(agent_assignment_router(ARTIFACT_TYPE_ASSIGNMENTS))
