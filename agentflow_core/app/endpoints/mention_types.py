"""Mention type API endpoints.

The mention type catalog (``/mention-types``) holds the system types that ship with the platform (id
``system:<name>``) and the tenant's custom types (id: the row UUID): list, detail, create, partial update (including
catalog availability), delete, and a ``search`` action for a type's options. Agent assignment
(``/agents/{agent_id}/mention-types``) is built by ``agent_assignment_router``; the composer searches an assigned type
through ``/agents/{agent_id}/mention-types/{mention_type_id}/search``. ``/mentions/resolve`` and ``/mentions/hover``
render mention badges already written into messages. Errors are ``ApiError`` bodies.

``available`` is the type's one switch: an unavailable type is not offered in the composer, cannot be searched,
assigned, or resolved into context for new messages, and still renders in saved conversations.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, Path, Query, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials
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
from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.authorization import AGENT_AUTHOR, READ_ONLY, TENANT_ADMIN, authorize
from agentflow_core.app.endpoints.agent_assignment_routes import (
    AgentAssignmentSpec,
    AgentIdPath,
    AgentIds,
    agent_assignment_router,
    allow_assignment_read,
    load_assignment_agent,
)
from agentflow_core.app.endpoints.knowledge_base_scope import bind_knowledge_base_scope_authority
from agentflow_core.app.endpoints.principal_guards import is_tenant_admin_principal
from agentflow_core.app.endpoints.request_context import set_request_tool_context
from agentflow_core.app.endpoints.resource_models import CatalogResourceBase, ResourceAgentRef
from agentflow_core.app.endpoints.shared import REQUEST_ID_LIST_MAX_ITEMS, invalidate_agent_resource_runtime_cache
from agentflow_core.app.middleware.auth import get_current_user, security
from agentflow_core.database._sqlstate import PG_UNIQUE_VIOLATION, sqlstate
from agentflow_core.database.base import AgentRef
from agentflow_core.database.connection import get_database
from agentflow_core.database.errors import AgentsNotFoundError, ConstraintViolation
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.database.session import DbSession
from agentflow_core.error_codes import ErrorCode
from agentflow_core.icons.contracts import IconSelection
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.mentions.assignments import assigned_mention_type_keys, selection_with
from agentflow_core.mentions.catalog import (
    find_mention_type_by_id,
    get_mention_type,
    get_mention_type_by_id,
    list_mention_types,
    mention_types_from_rows,
    read_mention_type_rows,
)
from agentflow_core.mentions.defaults import get_builtin_mention_definitions
from agentflow_core.mentions.models import (
    DEFAULT_MENTION_TRIGGER,
    MENTION_KEY_PATTERN,
    MENTION_TRIGGER_OPTIONS,
    DataObjectMentionConfig,
    MentionDataObject,
    MentionDefinition,
    MentionDrawerConfig,
    MentionOption,
    MentionOptionHoverField,
    MentionSearchContext,
    MentionTrigger,
    MentionTriggerOption,
)
from agentflow_core.mentions.providers import (
    MentionDataObjectCatalogProvider,
    MentionProviderError,
    MentionSourceUnavailableError,
    connected_mention_providers,
    get_data_object_catalog_provider,
    get_provider,
    hydrate_mention_context,
    list_provider_metadata,
    registered_provider,
    require_mention_provider_available,
    search_mentions,
)
from agentflow_core.mentions.store import MentionTypeStore
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.prompts.block_registry import invalidate_tenant_prompt_block_cache
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.async_tasks import bounded_gather

router = APIRouter(tags=["mention-types"])
logger = get_logger()

_MENTION_TYPE_ADMIN_MESSAGE = "Tenant admin permission required for mention type changes."
_DATA_OBJECT_PROVIDER_DIAGNOSTIC_SLUG = "_data_object_catalog_provider"
_UUID_PATTERN = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_MENTION_NAME_BODY = MENTION_KEY_PATTERN.removeprefix("^").removesuffix("$")

CurrentUser = Annotated[AuthenticatedPrincipal, Depends(get_current_user)]
MentionTypeAdmin = Annotated[AuthenticatedPrincipal, authorize(TENANT_ADMIN, detail=_MENTION_TYPE_ADMIN_MESSAGE)]
Credentials = Annotated[HTTPAuthorizationCredentials | None, Depends(security)]
# ``system:<name>`` for system types, the lowercase row UUID for custom types.
MentionTypeId = Annotated[
    str, Field(min_length=1, max_length=72, pattern=rf"^(system:{_MENTION_NAME_BODY}|{_UUID_PATTERN})$")
]
MentionTypeIdPath = Annotated[MentionTypeId, Path(description="The mention type id")]
SearchQuery = Annotated[str, Query(max_length=256, description="Text to match against the type's options")]
SearchLimit = Annotated[int, Query(ge=1, le=50, description="Maximum number of options")]


class MentionTypeProvider(BaseModel):
    """A developer-owned adapter a mention type's ``provider_key`` selects."""

    key: str
    label: str
    description: str
    generic_search_available: bool
    generic_hydration_available: bool
    custom_config_available: bool = Field(description="Whether tenant admins may create types on this provider.")
    config_schema: dict[str, JsonValue]
    integration_id: str | None


class MentionTypeSummary(CatalogResourceBase):
    """A catalog mention type. ``name`` is the type's stable key in mention references and the model's catalog."""

    label: str
    trigger: MentionTrigger
    icon: str
    icon_color: str
    provider_key: str
    display_config: dict[str, JsonValue]
    drawer_config: dict[str, JsonValue]
    hover_config: dict[str, JsonValue]
    enrichment_config: dict[str, JsonValue]
    ref_config: dict[str, str] = Field(description="How mentions of this type are referenced in message content.")
    searchable: bool = Field(description="Whether the type's provider offers option search.")
    source_connected: bool = Field(
        description="Whether the type's provider is registered and its integration, if any, is configured."
    )


class MentionTypeDetail(MentionTypeSummary):
    """A catalog mention type with its provider configuration."""

    source_config: dict[str, JsonValue] | None = Field(
        description="The editable provider configuration; present only when the caller may edit the type."
    )


class MentionTypeCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64, pattern=MENTION_KEY_PATTERN)
    label: str = Field(min_length=1, max_length=255)
    description: str = Field(default="", max_length=1024)
    trigger: MentionTrigger = DEFAULT_MENTION_TRIGGER
    icon: IconSelection = Field(default="keyword-tag", max_length=100)
    icon_color: str = Field(default="gray", max_length=64)
    provider_key: str = Field(default="static", min_length=1, max_length=64, pattern=MENTION_KEY_PATTERN)
    source_config: dict[str, Any] = Field(default_factory=dict)
    display_config: dict[str, Any] = Field(default_factory=dict)
    drawer_config: dict[str, Any] = Field(default_factory=dict)
    hover_config: dict[str, Any] = Field(default_factory=dict)
    enrichment_config: dict[str, Any] = Field(default_factory=dict)
    agent_ids: AgentIds = Field(default_factory=list, max_length=REQUEST_ID_LIST_MAX_ITEMS)


_DEFINITION_FIELDS = frozenset(
    {
        "label",
        "description",
        "trigger",
        "icon",
        "icon_color",
        "provider_key",
        "source_config",
        "display_config",
        "drawer_config",
        "hover_config",
        "enrichment_config",
    }
)


class MentionTypeUpdateRequest(BaseModel):
    """Partial update. System mention types accept only ``available``."""

    model_config = ConfigDict(extra="forbid")

    label: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=1024)
    trigger: MentionTrigger | None = None
    icon: IconSelection | None = Field(default=None, max_length=100)
    icon_color: str | None = Field(default=None, max_length=64)
    provider_key: str | None = Field(default=None, min_length=1, max_length=64, pattern=MENTION_KEY_PATTERN)
    source_config: dict[str, Any] | None = None
    display_config: dict[str, Any] | None = None
    drawer_config: dict[str, Any] | None = None
    hover_config: dict[str, Any] | None = None
    enrichment_config: dict[str, Any] | None = None
    available: StrictBool | None = None

    @model_validator(mode="after")
    def _require_a_change(self) -> MentionTypeUpdateRequest:
        if not self.definition_fields and self.available is None:
            raise ValueError("At least one mention type field change must be provided")
        return self

    @property
    def definition_fields(self) -> set[str]:
        """The requested fields besides ``available``."""
        return self.model_fields_set & _DEFINITION_FIELDS


class MentionDataObjectPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mention_key: str = Field(min_length=1, max_length=64, pattern=MENTION_KEY_PATTERN)
    icon: str = Field(default="keyword-tag", min_length=1, max_length=100)
    icon_color: str = Field(default="gray", min_length=1, max_length=64)
    source_config: DataObjectMentionConfig
    query: str = Field(default="", max_length=256)


class MentionDataObjectPreviewResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    options: list[MentionOption]
    context: str | None = None


class MentionTypeEditorOptionsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allowed_triggers: list[MentionTriggerOption]
    default_trigger: MentionTrigger


def _permission_denied() -> ApiError:
    return ApiError(status.HTTP_403_FORBIDDEN, ErrorCode.MENTION_TYPE_ADMIN_REQUIRED, _MENTION_TYPE_ADMIN_MESSAGE)


async def _is_mention_type_admin(current_user: AuthenticatedPrincipal) -> bool:
    return await is_tenant_admin_principal(current_user, detail=_MENTION_TYPE_ADMIN_MESSAGE)


async def _require_mention_type_admin(current_user: AuthenticatedPrincipal) -> None:
    """Tenant-admin gate for definitions, catalog availability, agent assignments, and data-object authoring."""
    if not await _is_mention_type_admin(current_user):
        raise _permission_denied()


def _mention_type_not_found(mention_type_id: str) -> ApiError:
    return ApiError(
        status.HTTP_404_NOT_FOUND,
        ErrorCode.MENTION_TYPE_NOT_FOUND,
        f"Mention type '{mention_type_id}' not found.",
        {"mention_type_id": mention_type_id},
    )


def _invalid(message: str) -> ApiError:
    return ApiError(status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorCode.MENTION_TYPE_INVALID, message)


def _not_editable(message: str) -> ApiError:
    return ApiError(status.HTTP_409_CONFLICT, ErrorCode.MENTION_TYPE_NOT_EDITABLE, message)


def _source_unavailable(exc: MentionSourceUnavailableError) -> ApiError:
    return ApiError(status.HTTP_409_CONFLICT, ErrorCode.MENTION_TYPE_SOURCE_UNAVAILABLE, str(exc))


def _unavailable(definition: MentionDefinition) -> ApiError:
    return ApiError(
        status.HTTP_409_CONFLICT,
        ErrorCode.MENTION_TYPE_UNAVAILABLE,
        f"Mention type '{definition.key}' is unavailable in this workspace.",
        {"mention_type_id": definition.id},
    )


async def _require_mention_type(db: PostgreSQLSessionPool, mention_type_id: str) -> MentionDefinition:
    definition = await get_mention_type_by_id(db, mention_type_id)
    if definition is None:
        raise _mention_type_not_found(mention_type_id)
    return definition


def _is_custom(definition: MentionDefinition) -> bool:
    return not definition.is_system and bool(definition.created_by_user_id)


def _has_configurable_provider(definition: MentionDefinition) -> bool:
    provider = registered_provider(definition.provider_key)
    return provider is not None and provider.custom_config_available


def _guard_editable_definition(definition: MentionDefinition) -> None:
    if not _is_custom(definition):
        raise _not_editable(
            f"Mention type '{definition.key}' is a system mention type; only its availability can change."
        )
    if not _has_configurable_provider(definition):
        raise _not_editable(f"Mention type '{definition.key}' cannot be edited from settings.")


def _validate_definition_payload(
    payload: MentionTypeCreateRequest | MentionTypeUpdateRequest,
    *,
    existing_definition: MentionDefinition | None = None,
) -> MentionDefinition:
    if isinstance(payload, MentionTypeCreateRequest):
        data = {"id": "preview", "key": payload.name, **payload.model_dump(exclude={"name", "agent_ids"})}
    elif existing_definition is not None:
        data = {
            **existing_definition.model_dump(mode="python"),
            **payload.model_dump(include=payload.definition_fields),
        }
    else:
        raise ValueError("existing_definition is required for mention type updates")
    try:
        candidate = MentionDefinition(**data)
    except ValidationError as exc:
        raise _invalid(str(exc)) from None
    try:
        provider = get_provider(candidate.provider_key)
    except MentionProviderError as exc:
        raise _invalid(str(exc)) from None
    if not provider.custom_config_available:
        raise _invalid(f"Mention provider '{provider.key}' is not available for tenant-configured mention types.")
    try:
        provider.validate_source_config(candidate.source_config)
    except MentionProviderError as exc:
        raise _invalid(str(exc)) from None
    return candidate


async def _require_source_available(definition: MentionDefinition) -> None:
    try:
        provider = get_provider(definition.provider_key)
        await require_mention_provider_available(provider)
        await provider.validate_configurable_source_available(definition.source_config)
    except MentionSourceUnavailableError as exc:
        raise _source_unavailable(exc) from None
    except MentionProviderError as exc:
        raise _invalid(str(exc)) from None


def _agents_by_key(
    selections: list[tuple[AgentRef, list[str] | None]], definitions: list[MentionDefinition]
) -> dict[str, list[AgentRef]]:
    """Each type key's assigned agents: those without a selection, plus those whose selection lists the key."""
    agents: dict[str, list[AgentRef]] = {definition.key: [] for definition in definitions}
    for agent, selection in selections:
        for key in agents if selection is None else (key for key in selection if key in agents):
            agents[key].append(agent)
    return agents


async def _summaries(
    definitions: list[MentionDefinition],
    selections: list[tuple[AgentRef, list[str] | None]],
    *,
    current_user: AuthenticatedPrincipal,
) -> list[MentionTypeSummary]:
    """Each definition with its visible agents, editability, and provider state."""
    agents_by_key = visible_agent_associations(_agents_by_key(selections, definitions), principal=current_user)
    can_write = any(_is_custom(definition) for definition in definitions) and await _is_mention_type_admin(current_user)
    connected = await connected_mention_providers(definition.provider_key for definition in definitions)
    summaries = []
    for definition in definitions:
        provider = registered_provider(definition.provider_key)
        summaries.append(
            MentionTypeSummary(
                id=definition.id,
                name=definition.key,
                description=definition.description,
                source="custom" if _is_custom(definition) else "system",
                available=definition.available,
                editable=can_write and _is_custom(definition) and _has_configurable_provider(definition),
                # New agents start without a mention type selection, which assigns every type.
                default_for_new_agent=True,
                agents=[ResourceAgentRef(id=agent.id, name=agent.name) for agent in agents_by_key[definition.key]],
                created_at=definition.created_at,
                updated_at=definition.updated_at,
                label=definition.label,
                trigger=definition.trigger,
                icon=definition.icon,
                icon_color=definition.icon_color,
                provider_key=definition.provider_key,
                display_config=definition.display_config,
                drawer_config=definition.drawer_config,
                hover_config=definition.hover_config,
                enrichment_config=definition.enrichment_config,
                ref_config=definition.ref_config,
                searchable=provider is not None and provider.generic_search_available,
                source_connected=definition.provider_key in connected,
            )
        )
    return summaries


async def _read_summary(
    db: PostgreSQLSessionPool, definition: MentionDefinition, *, current_user: AuthenticatedPrincipal
) -> MentionTypeSummary:
    [summary] = await _summaries(
        [definition], await MentionTypeStore(db).list_agent_mention_type_selections(), current_user=current_user
    )
    return summary


async def _read_detail(
    db: PostgreSQLSessionPool, definition: MentionDefinition, *, current_user: AuthenticatedPrincipal
) -> MentionTypeDetail:
    summary = await _read_summary(db, definition, current_user=current_user)
    return MentionTypeDetail(
        **summary.model_dump(), source_config=definition.source_config if summary.editable else None
    )


def _name_taken(name: str) -> ApiError:
    return ApiError(
        status.HTTP_409_CONFLICT, ErrorCode.MENTION_TYPE_NAME_TAKEN, f"Mention type '{name}' already exists."
    )


# Mention types are built-in plus custom definitions; providers and data objects are code/integration catalogs.
MENTION_TYPE_LIST_LIMIT = 200
MENTION_PROVIDER_LIST_LIMIT = 100
MENTION_DATA_OBJECT_LIST_LIMIT = 1000


@router.get(
    "/mention-types",
    summary="List mention types",
    response_model=list[MentionTypeSummary],
)
async def list_mention_type_catalog(
    current_user: CurrentUser,
    include_unavailable: Annotated[bool, Query(description="Include unavailable mention types")] = False,
    name: Annotated[
        str | None,
        Query(description="Only the mention type with this exact name", max_length=64, pattern=MENTION_KEY_PATTERN),
    ] = None,
    limit: Annotated[
        int, Query(ge=1, le=MENTION_TYPE_LIST_LIMIT, description="Most mention types to return")
    ] = MENTION_TYPE_LIST_LIMIT,
) -> list[MentionTypeSummary]:
    db = await get_database()
    async with db.async_session_factory() as session:
        rows, availability = await read_mention_type_rows(db, session=session)
        selections = await MentionTypeStore(db).list_agent_mention_type_selections(session=session)
    definitions = mention_types_from_rows(rows, availability, include_unavailable=include_unavailable)
    if name is not None:
        definitions = [definition for definition in definitions if definition.key == name]
    # Built-in and custom definitions merge with availability in code, so the cap applies to the merged catalog.
    return await _summaries(definitions[:limit], selections, current_user=current_user)


@router.get(
    "/mention-types/providers",
    summary="List mention type providers",
    response_model=list[MentionTypeProvider],
    dependencies=[Depends(get_current_user)],
)
async def list_mention_type_providers(
    limit: Annotated[
        int, Query(ge=1, le=MENTION_PROVIDER_LIST_LIMIT, description="Most providers to return")
    ] = MENTION_PROVIDER_LIST_LIMIT,
) -> list[MentionTypeProvider]:
    get_builtin_mention_definitions()
    return [MentionTypeProvider(**provider) for provider in list_provider_metadata()[:limit]]


@router.get(
    "/mention-types/editor-options",
    summary="Get mention type editor options",
    response_model=MentionTypeEditorOptionsResponse,
    dependencies=[Depends(get_current_user)],
)
def get_mention_type_editor_options() -> MentionTypeEditorOptionsResponse:
    return MentionTypeEditorOptionsResponse(
        allowed_triggers=list(MENTION_TRIGGER_OPTIONS),
        default_trigger=DEFAULT_MENTION_TRIGGER,
    )


def _get_data_object_provider() -> MentionDataObjectCatalogProvider:
    get_builtin_mention_definitions()
    return get_data_object_catalog_provider()


def _data_object_catalog_diagnostic(*, code: str, reason: str) -> MentionDataObject:
    safe_reason = redact_text(reason, max_chars=400)
    logger.warning(
        f"Data-object mention catalog is unavailable: {safe_reason}",
        event="mention.data_object_catalog.unavailable",
        data={
            "reason_code": code,
            "reason": safe_reason,
        },
    )
    return MentionDataObject(
        slug=_DATA_OBJECT_PROVIDER_DIAGNOSTIC_SLUG,
        name="Data-object mention provider",
        object_type="managed",
        mention_supported=False,
        mention_unsupported_reason_code=code,
        mention_unsupported_reason=safe_reason,
    )


@router.get(
    "/mention-types/data-objects",
    summary="List the data objects mention types can be built on",
    response_model=list[MentionDataObject],
    responses=api_error_responses(403),
)
async def list_mention_data_objects(
    current_user: CurrentUser,
    credentials: Credentials,
    limit: Annotated[
        int, Query(ge=1, le=MENTION_DATA_OBJECT_LIST_LIMIT, description="Most data objects to return")
    ] = MENTION_DATA_OBJECT_LIST_LIMIT,
) -> list[MentionDataObject]:
    """Data objects with their mention support; an unreachable catalog is one diagnostic entry."""
    await _require_mention_type_admin(current_user)
    await set_request_tool_context(current_user=current_user, credentials=credentials)
    try:
        provider = _get_data_object_provider()
    except MentionProviderError as exc:
        return [_data_object_catalog_diagnostic(code="provider_not_available", reason=str(exc))]
    try:
        # The provider's catalog is an external API with no paging contract, so the cap applies to its answer.
        return (await provider.list_data_objects())[:limit]
    except MentionProviderError as exc:
        return [
            _data_object_catalog_diagnostic(
                code="provider_runtime_error",
                reason=f"The data-object catalog request failed: {exc}",
            )
        ]


@router.post(
    "/mention-types/data-objects/preview",
    summary="Preview a data-object mention type",
    response_model=MentionDataObjectPreviewResponse,
    responses=api_error_responses(403, 409, 422),
)
async def preview_mention_data_object(
    request: Annotated[MentionDataObjectPreviewRequest, Body()],
    current_user: MentionTypeAdmin,
    credentials: Credentials,
) -> MentionDataObjectPreviewResponse:
    await set_request_tool_context(current_user=current_user, credentials=credentials)
    try:
        provider = _get_data_object_provider()
    except MentionProviderError as exc:
        raise ApiError(status.HTTP_409_CONFLICT, ErrorCode.MENTION_TYPE_SOURCE_UNAVAILABLE, str(exc)) from None
    definition = MentionDefinition(
        id="preview",
        key=request.mention_key,
        label="Preview",
        icon=request.icon,
        icon_color=request.icon_color,
        provider_key=provider.key,
        source_config=request.source_config.model_dump(mode="python", exclude_none=True),
    )
    try:
        options = await search_mentions(
            definition,
            query=request.query,
            limit=10,
            context=MentionSearchContext(current_user=current_user),
        )
        context = None
        if options:
            hydrated = await hydrate_mention_context(
                definition,
                ref_id=options[0]["id"],
                ref=options[0].get("metadata"),
            )
            context = hydrated["content"] if hydrated is not None else None
    except MentionSourceUnavailableError as exc:
        raise _source_unavailable(exc) from None
    except MentionProviderError as exc:
        raise _invalid(str(exc)) from None
    return MentionDataObjectPreviewResponse(
        options=[MentionOption.model_validate(option) for option in options],
        context=context,
    )


@router.get(
    "/mention-types/{mention_type_id}",
    summary="Get a mention type",
    response_model=MentionTypeDetail,
    responses=api_error_responses(404),
)
async def get_mention_type_detail(mention_type_id: MentionTypeIdPath, current_user: CurrentUser) -> MentionTypeDetail:
    db = await get_database()
    definition = await _require_mention_type(db, mention_type_id)
    return await _read_detail(db, definition, current_user=current_user)


@router.post(
    "/mention-types",
    summary="Create a mention type",
    status_code=status.HTTP_201_CREATED,
    response_model=MentionTypeDetail,
    responses=api_error_responses(403, 404, 409, 422),
)
async def create_mention_type(request: MentionTypeCreateRequest, current_user: MentionTypeAdmin) -> MentionTypeDetail:
    """Create a custom mention type and assign it to ``agent_ids`` atomically: an unknown agent writes nothing."""
    db = await get_database()
    if await get_mention_type(db, request.name) is not None:
        raise _name_taken(request.name)
    candidate = _validate_definition_payload(request)
    await _require_source_available(candidate)
    try:
        row = await MentionTypeStore(db).create_db_mention_type(
            key=request.name,
            label=request.label,
            description=request.description,
            trigger=request.trigger,
            icon=request.icon,
            icon_color=request.icon_color,
            provider_key=request.provider_key,
            source_config=request.source_config,
            display_config=request.display_config,
            drawer_config=request.drawer_config,
            hover_config=request.hover_config,
            enrichment_config=request.enrichment_config,
            created_by_user_id=current_user.user_id,
            agent_ids=request.agent_ids,
        )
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
        raise _name_taken(request.name) from exc
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    for agent_id in request.agent_ids:
        await invalidate_agent_resource_runtime_cache(agent_id, tools=False, operation="mention type creation")
    return await _read_detail(db, await _require_mention_type(db, row["id"]), current_user=current_user)


@router.patch(
    "/mention-types/{mention_type_id}",
    summary="Update a mention type",
    response_model=MentionTypeDetail,
    responses=api_error_responses(403, 404, 409, 422),
)
async def update_mention_type(
    request: MentionTypeUpdateRequest, mention_type_id: MentionTypeIdPath, current_user: MentionTypeAdmin
) -> MentionTypeDetail:
    """Update a type's definition and catalog availability."""
    db = await get_database()
    definition = await _require_mention_type(db, mention_type_id)
    if request.definition_fields:
        _guard_editable_definition(definition)
        candidate = _validate_definition_payload(request, existing_definition=definition)
        if {"provider_key", "source_config"} & request.definition_fields:
            await _require_source_available(candidate)
        row = await MentionTypeStore(db).update_db_mention_type(
            definition.id, **request.model_dump(include=request.definition_fields, exclude_none=True)
        )
        if row is None:
            raise _mention_type_not_found(mention_type_id)
    if request.available is not None:
        await MentionTypeStore(db).set_db_mention_type_available(definition.key, request.available)
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    return await _read_detail(db, await _require_mention_type(db, mention_type_id), current_user=current_user)


@router.delete(
    "/mention-types/{mention_type_id}",
    summary="Delete a mention type",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses=api_error_responses(403, 404, 409),
)
async def delete_mention_type(mention_type_id: MentionTypeIdPath, current_user: MentionTypeAdmin) -> Response:
    """Delete a custom mention type and unassign it from every agent. Saved mentions of it still render."""
    db = await get_database()
    definition = await _require_mention_type(db, mention_type_id)
    if not _is_custom(definition):
        raise _not_editable(f"Mention type '{definition.key}' is a system mention type and cannot be deleted.")
    if not await MentionTypeStore(db).delete_db_mention_type(definition.id):
        raise _mention_type_not_found(mention_type_id)
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _search_options(
    request: Request,
    definition: MentionDefinition,
    *,
    q: str,
    limit: int,
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
    agent_id: str | None = None,
) -> list[MentionOption]:
    await set_request_tool_context(current_user=current_user, credentials=credentials)
    await bind_knowledge_base_scope_authority(request, current_user)
    try:
        options = await search_mentions(
            definition,
            query=q,
            limit=limit,
            context=MentionSearchContext(current_user=current_user, agent_id=agent_id),
        )
    except MentionSourceUnavailableError as exc:
        raise _source_unavailable(exc) from None
    except MentionProviderError as exc:
        raise _invalid(str(exc)) from None
    return [MentionOption.model_validate(option) for option in options]


@router.get(
    "/mention-types/{mention_type_id}/search",
    summary="Search a mention type's options",
    response_model=list[MentionOption],
    responses=api_error_responses(404, 409, 422),
)
async def search_mention_type_options(
    request: Request,
    mention_type_id: MentionTypeIdPath,
    current_user: CurrentUser,
    credentials: Credentials,
    q: SearchQuery = "",
    limit: SearchLimit = 10,
) -> list[MentionOption]:
    definition = await _require_mention_type(await get_database(), mention_type_id)
    if not definition.available:
        raise _unavailable(definition)
    return await _search_options(
        request, definition, q=q, limit=limit, current_user=current_user, credentials=credentials
    )


@router.get(
    "/agents/{agent_id}/mention-types/{mention_type_id}/search",
    summary="Search the options of a mention type assigned to the agent",
    response_model=list[MentionOption],
    responses=api_error_responses(403, 404, 409, 422),
)
async def search_agent_mention_type_options(
    request: Request,
    agent_id: AgentIdPath,
    mention_type_id: MentionTypeIdPath,
    current_user: CurrentUser,
    credentials: Credentials,
    q: SearchQuery = "",
    limit: SearchLimit = 10,
) -> list[MentionOption]:
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        agent = await load_assignment_agent(agent_id, current_user, session=session)
        rows, availability = await read_mention_type_rows(db, session=session)
        [(_agent, selection)] = await MentionTypeStore(db).list_agent_mention_type_selections(
            agent_id=agent.id, session=session
        )
    definition = find_mention_type_by_id(rows, availability, mention_type_id)
    if definition is None:
        raise _mention_type_not_found(mention_type_id)
    if not definition.available:
        raise _unavailable(definition)
    if selection is not None and definition.key not in selection:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.MENTION_TYPE_NOT_ASSIGNED,
            f"Mention type '{definition.key}' is not assigned to agent '{agent.name}'.",
            {"mention_type_id": definition.id, "agent_id": agent.id},
        )
    return await _search_options(
        request,
        definition,
        q=q,
        limit=limit,
        current_user=current_user,
        credentials=credentials,
        agent_id=agent.id,
    )


async def _list_agent_mention_types(
    agent: AgentRef, current_user: AuthenticatedPrincipal, include_unavailable: bool, session: DbSession
) -> list[MentionTypeSummary]:
    db = await get_database()
    rows, availability = await read_mention_type_rows(db, session=session)
    selections = await MentionTypeStore(db).list_agent_mention_type_selections(session=session)
    definitions = mention_types_from_rows(rows, availability, include_unavailable=True)
    [selection] = [selection for selection_agent, selection in selections if selection_agent.id == agent.id]
    assigned = set(assigned_mention_type_keys(selection, [definition.key for definition in definitions]))
    definitions = [
        definition
        for definition in definitions
        if definition.key in assigned and (include_unavailable or definition.available)
    ]
    return await _summaries(definitions, selections, current_user=current_user)


async def _assign_mention_type(
    agent: AgentRef, mention_type_id: str, current_user: AuthenticatedPrincipal
) -> MentionTypeSummary:
    db = await get_database()
    definition = await _require_mention_type(db, mention_type_id)
    if not definition.available:
        raise _unavailable(definition)
    await MentionTypeStore(db).update_agent_mention_type_selection(
        agent.id, lambda selection: selection_with(selection, definition.key)
    )
    await invalidate_agent_resource_runtime_cache(agent.id, tools=False, operation="mention type assignment")
    return await _read_summary(db, definition, current_user=current_user)


async def _unassign_mention_type(agent: AgentRef, mention_type_id: str, _current_user: AuthenticatedPrincipal) -> None:
    db = await get_database()
    definition = await _require_mention_type(db, mention_type_id)
    catalog_keys = [item.key for item in await list_mention_types(db, include_unavailable=True)]

    def without(selection: list[str] | None) -> list[str] | None:
        if selection is not None and definition.key not in selection:
            return selection
        return [key for key in (catalog_keys if selection is None else selection) if key != definition.key]

    await MentionTypeStore(db).update_agent_mention_type_selection(agent.id, without)
    await invalidate_agent_resource_runtime_cache(agent.id, tools=False, operation="mention type unassignment")


router.include_router(
    agent_assignment_router(
        AgentAssignmentSpec(
            segment="mention-types",
            id_param="mention_type_id",
            id_type=MentionTypeId,
            response_model=MentionTypeSummary,
            authorize_read=allow_assignment_read,
            write_policy=authorize(
                AGENT_AUTHOR, detail="A signed-in user is required to change an agent's mention types."
            ),
            list_assigned=_list_agent_mention_types,
            assign=_assign_mention_type,
            unassign=_unassign_mention_type,
        )
    )
)


MAX_MENTION_RESOLVE_REFS = 100
MENTION_RESOLVE_MAX_CONCURRENCY = 8


class MentionResolveRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: str = Field(min_length=1, max_length=128)
    id: str = Field(min_length=1, max_length=256)


class MentionResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    refs: list[MentionResolveRef] = Field(min_length=1, max_length=MAX_MENTION_RESOLVE_REFS)


class MentionResolveResult(BaseModel):
    """A badge's live identity, or the fact that it no longer has one.

    ``resolved`` carries everything the caller needs to render and act on the
    badge; ``unavailable`` carries none of it, so a caller cannot accidentally
    paint a missing entity as a live one. ``type`` and ``id`` always echo the
    requested reference so clients can correlate each result.
    """

    model_config = ConfigDict(extra="forbid")

    type: str
    id: str
    status: Literal["resolved", "unavailable"]
    name: str | None = None
    icon: str | None = None
    icon_color: str | None = None
    drawer: MentionDrawerConfig | None = None

    @model_validator(mode="after")
    def _validate_status_contract(self) -> MentionResolveResult:
        present = (self.name, self.icon, self.icon_color, self.drawer)
        if self.status == "resolved" and not all(field is not None for field in present):
            raise ValueError("resolved results carry name, icon, icon_color and drawer")
        if self.status == "unavailable" and any(field is not None for field in present):
            raise ValueError("unavailable results carry no identity or behavior")
        return self


class MentionResolveResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    results: list[MentionResolveResult]


async def _resolve_one_mention(
    definitions_by_id_or_key: dict[str, MentionDefinition],
    ref: MentionResolveRef,
    bulk_hydrated: dict[tuple[str, str], Any] | None = None,
) -> MentionResolveResult:
    unavailable = MentionResolveResult(type=ref.type, id=ref.id, status="unavailable")
    definition = definitions_by_id_or_key.get(ref.type)
    if definition is None:
        return unavailable
    try:
        provider = get_provider(definition.provider_key)
        key = (ref.type, ref.id)
        hydrated = (
            bulk_hydrated[key]
            if bulk_hydrated is not None and key in bulk_hydrated
            else await provider.hydrate(definition, ref_id=ref.id)
        )
    except (MentionProviderError, NotImplementedError) as exc:
        logger.warning(
            "Mention resolve failed",
            event="mention.resolve.failed",
            data={"type": ref.type, "id": redact_text(ref.id), "error": redact_text(str(exc))},
        )
        return unavailable
    if hydrated is None:
        logger.info(
            "Mention resolve returned unavailable",
            event="mention.resolve.unavailable",
            data={"type": ref.type, "id": redact_text(ref.id), "reason": "provider returned no identity"},
        )
        return unavailable
    if not hydrated.name.strip():
        logger.info(
            "Mention resolve returned unavailable",
            event="mention.resolve.unavailable",
            data={"type": ref.type, "id": redact_text(ref.id), "reason": "provider returned no display name"},
        )
        return unavailable
    return MentionResolveResult(
        type=ref.type,
        id=ref.id,
        status="resolved",
        name=hydrated.name,
        icon=definition.icon,
        icon_color=definition.icon_color,
        drawer=MentionDrawerConfig(**definition.drawer_config),
    )


class MentionHoverResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fields: list[MentionOptionHoverField] = Field(default_factory=list)


@router.post(
    "/mentions/hover",
    summary="Mention Hover Detail",
    response_model=MentionHoverResponse,
    dependencies=[authorize(READ_ONLY)],
)
async def mention_hover(
    request: Request,
    body: Annotated[MentionResolveRef, Body()],
    current_user: CurrentUser,
    credentials: Credentials,
) -> MentionHoverResponse:
    """Detail rows for one mention, fetched when someone hovers its badge.

    Deliberately separate from ``/mentions/resolve``: that call renders every
    badge in a transcript and stays identity-only, while this pulls record
    content for exactly one badge, only once someone asks for it. Values and
    their labels are read live, so a renamed field updates hovers on transcripts
    already written. Unavailable types still hover: they render in saved conversations.
    """
    await set_request_tool_context(current_user=current_user, credentials=credentials)
    await bind_knowledge_base_scope_authority(request, current_user)
    db = await get_database()
    definition = await get_mention_type(db, body.type)
    if definition is None:
        return MentionHoverResponse()

    try:
        provider = get_provider(definition.provider_key)
        hover = await provider.hover(definition, ref_id=body.id)
    except (MentionProviderError, NotImplementedError) as exc:
        logger.warning(
            f"Mention hover failed for {definition.key} {body.id}: {redact_text(str(exc))}",
            event="mention.hover.failed",
        )
        return MentionHoverResponse()

    return MentionHoverResponse(fields=list(hover.fields) if hover else [])


@router.post(
    "/mentions/resolve",
    summary="Resolve Mention Badges",
    response_model=MentionResolveResponse,
    dependencies=[authorize(READ_ONLY)],
)
async def resolve_mentions(
    request: Request,
    body: Annotated[MentionResolveRequest, Body()],
    current_user: CurrentUser,
    credentials: Credentials,
) -> MentionResolveResponse:
    """Resolve mention references to their current display identity and behavior.

    This is identity only — the caller gets a name, not the entity's contents —
    so rendering a transcript's badges never pulls channel history or email
    bodies. Anything that no longer exists, or is not visible to this caller,
    comes back ``unavailable`` with no name rather than echoing the id. Types
    that are unavailable in the workspace still resolve, so saved conversations
    render.

    ``icon``, ``icon_color`` and ``drawer`` come from the mention *type*
    definition rather than the persisted tag, so a tenant retitling a drawer or
    recoloring a badge applies retroactively to transcripts already written.
    """
    await set_request_tool_context(current_user=current_user, credentials=credentials)
    await bind_knowledge_base_scope_authority(request, current_user)
    db = await get_database()
    deduped = list({(ref.type, ref.id): ref for ref in body.refs}.values())
    definitions = await list_mention_types(db, include_unavailable=True)
    definitions_by_id_or_key = {
        id_or_key: definition for definition in definitions for id_or_key in (definition.id, definition.key)
    }
    bulk_hydrated: dict[tuple[str, str], Any] = {}
    bulk_groups: dict[tuple[str, int], tuple[MentionDefinition, Any, list[MentionResolveRef]]] = {}
    for ref in deduped:
        definition = definitions_by_id_or_key.get(ref.type)
        if definition is None:
            continue
        try:
            provider = get_provider(definition.provider_key)
        except MentionProviderError:
            continue
        if not callable(getattr(type(provider), "hydrate_many", None)):
            continue
        group_key = (definition.id or definition.key, id(provider))
        if group_key not in bulk_groups:
            bulk_groups[group_key] = (definition, provider, [])
        bulk_groups[group_key][2].append(ref)

    for definition, provider, refs in bulk_groups.values():
        try:
            hydrated_by_id = await provider.hydrate_many(
                definition,
                ref_ids=[ref.id for ref in refs],
            )
        except (MentionProviderError, NotImplementedError):
            # Preserve the existing per-reference error isolation when a bulk
            # optimization is unavailable at runtime.
            continue
        for ref in refs:
            bulk_hydrated[(ref.type, ref.id)] = hydrated_by_id.get(ref.id)

    async def _resolve_bounded(ref: MentionResolveRef) -> MentionResolveResult:
        return await _resolve_one_mention(definitions_by_id_or_key, ref, bulk_hydrated)

    results = await bounded_gather(
        *(_resolve_bounded(ref) for ref in deduped), max_concurrent=MENTION_RESOLVE_MAX_CONCURRENCY
    )
    return MentionResolveResponse(results=list(results))
