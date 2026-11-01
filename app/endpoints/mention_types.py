from __future__ import annotations

import asyncio
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.endpoints.knowledge_base_scope import bind_knowledge_base_scope_authority
from app.endpoints.principal_guards import require_tenant_admin_principal
from app.endpoints.request_context import set_request_tool_context
from app.endpoints.shared import (
    MessageResponse,
    ResourceAvailabilityUpdate,
    mention_type_keys_from_metadata,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user, security
from framework.agent_request_options import validate_exact_non_empty_string
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.mentions.catalog import (
    get_mention_type,
    list_mention_types,
    mention_type_to_dict,
    mention_types_from_rows,
    read_mention_type_rows,
    resolve_mention_type,
)
from framework.mentions.defaults import get_builtin_mention_definitions
from framework.mentions.models import (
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
from framework.mentions.providers import (
    MentionDataObjectCatalogProvider,
    MentionProviderError,
    MentionSourceUnavailableError,
    filter_available_mention_definitions,
    get_data_object_catalog_provider,
    get_provider,
    hydrate_mention_context,
    list_provider_metadata,
    require_mention_provider_available,
    search_mentions,
)
from framework.models.agent_models import AgentConfig
from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache
from framework.security.redaction import redact_text

router = APIRouter(tags=["mention-types"])
logger = get_logger()

_DATA_OBJECT_PROVIDER_DIAGNOSTIC_SLUG = "_data_object_catalog_provider"


async def _require_mention_type_admin(current_user: AuthenticatedPrincipal) -> None:
    await require_tenant_admin_principal(
        current_user,
        detail="Tenant admin permission required for mention type changes.",
    )


class MentionTypeCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=64, pattern=MENTION_KEY_PATTERN)
    label: str = Field(min_length=1, max_length=255)
    description: str = Field(default="", max_length=1024)
    trigger: MentionTrigger = DEFAULT_MENTION_TRIGGER
    icon: str = Field(default="keyword-tag", max_length=100)
    icon_color: str = Field(default="gray", max_length=64)
    provider_key: str = Field(default="static", min_length=1, max_length=64, pattern=MENTION_KEY_PATTERN)
    source_config: dict[str, Any] = Field(default_factory=dict)
    display_config: dict[str, Any] = Field(default_factory=dict)
    drawer_config: dict[str, Any] = Field(default_factory=dict)
    hover_config: dict[str, Any] = Field(default_factory=dict)
    enrichment_config: dict[str, Any] = Field(default_factory=dict)


class MentionTypeUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=1024)
    trigger: MentionTrigger | None = None
    icon: str | None = Field(default=None, max_length=100)
    icon_color: str | None = Field(default=None, max_length=64)
    provider_key: str | None = Field(default=None, min_length=1, max_length=64, pattern=MENTION_KEY_PATTERN)
    source_config: dict[str, Any] | None = None
    display_config: dict[str, Any] | None = None
    drawer_config: dict[str, Any] | None = None
    hover_config: dict[str, Any] | None = None
    enrichment_config: dict[str, Any] | None = None


class MentionTypeAvailabilityUpdate(ResourceAvailabilityUpdate):
    model_config = ConfigDict(extra="forbid")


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


class LegacyMentionDataObject(MentionDataObject):
    """Selectable data-object shape retained for existing REST consumers."""

    primary_key_field: str


def _legacy_selectable_data_object(data_object: MentionDataObject) -> LegacyMentionDataObject | None:
    if not data_object.mention_supported:
        return None
    supported_fields = [field for field in data_object.fields if field.mention_supported]
    supported_field_ids = {field.id for field in supported_fields}
    if not supported_fields or any(field_id not in supported_field_ids for field_id in data_object.primary_key_fields):
        return None
    return LegacyMentionDataObject.model_validate(
        {
            **data_object.model_dump(mode="python"),
            "primary_key_field": data_object.primary_key_fields[0],
            "fields": supported_fields,
        }
    )


class MentionTypeEditorOptionsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allowed_triggers: list[MentionTriggerOption]
    default_trigger: MentionTrigger


def _validate_definition_payload(
    payload: MentionTypeCreateRequest | MentionTypeUpdateRequest,
    *,
    existing_definition: MentionDefinition | None = None,
) -> MentionDefinition:
    if isinstance(payload, MentionTypeCreateRequest):
        data = {"id": "preview", **payload.model_dump()}
    elif existing_definition is not None:
        data = {
            **existing_definition.model_dump(mode="python"),
            **payload.model_dump(exclude_unset=True),
        }
    else:
        raise ValueError("existing_definition is required for mention type updates")
    try:
        candidate = MentionDefinition(**data)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

    try:
        provider = get_provider(candidate.provider_key)
    except MentionProviderError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if not provider.custom_config_available:
        raise HTTPException(
            status_code=400,
            detail=f"Mention provider '{provider.key}' is not available for tenant-configured mention types yet.",
        )
    try:
        provider.validate_configurable_source(candidate.source_config)
    except MentionProviderError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return candidate


async def _require_source_available(definition: MentionDefinition) -> None:
    try:
        provider = get_provider(definition.provider_key)
        await require_mention_provider_available(provider)
        await provider.validate_configurable_source_available(definition.source_config)
    except MentionSourceUnavailableError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except MentionProviderError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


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


async def _definition_response(
    db,
    id_or_key: str,
    *,
    include_source_config: bool = False,
) -> dict[str, Any]:
    definition = await get_mention_type(db, id_or_key)
    if definition is None:
        raise HTTPException(status_code=404, detail=f"Mention type '{id_or_key}' not found.")
    if include_source_config:
        _guard_editable_definition(definition)
    return mention_type_to_dict(definition, include_source_config=include_source_config)


def _guard_user_created_definition(definition: MentionDefinition) -> None:
    if definition.is_system or not definition.created_by_user_id:
        raise HTTPException(status_code=409, detail=f"Mention type '{definition.key}' is system-managed.")


def _guard_editable_definition(definition: MentionDefinition) -> None:
    _guard_user_created_definition(definition)
    try:
        provider = get_provider(definition.provider_key)
    except MentionProviderError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    if not provider.custom_config_available:
        raise HTTPException(
            status_code=409,
            detail=f"Mention type '{definition.key}' cannot be edited from settings.",
        )


async def _guard_unreferenced_definition(db: Any, definition: MentionDefinition) -> None:
    references = await db.list_agent_mention_type_references(definition.key)
    if not references:
        return
    agent_names = [reference.get("name") or reference["id"] for reference in references]
    visible_names = ", ".join(agent_names[:10])
    if len(agent_names) > 10:
        visible_names = f"{visible_names}, and {len(agent_names) - 10} more"
    raise HTTPException(
        status_code=409,
        detail=(
            f"Mention type '{definition.key}' is assigned to agents: {visible_names}. "
            "Remove it from those agents before deleting it."
        ),
    )


async def _get_agent_mention_config(db: Any, agent_id: str, *, session: Any = None) -> AgentConfig:
    """Read live mention assignments without constructing the agent's tool runtime."""
    try:
        validated_id = validate_exact_non_empty_string(agent_id, "agent_id", required=True)
    except ValueError:
        raise HTTPException(status_code=400, detail="Agent ID is required") from None
    assert validated_id is not None
    agent = await db.get_agent(validated_id, session=session)
    if agent is None or not agent.is_active:
        raise HTTPException(status_code=404, detail=f"Agent with ID '{agent_id}' not found")
    return agent


def _agent_mention_type_keys(agent: AgentConfig) -> list[str] | None:
    try:
        return mention_type_keys_from_metadata(agent.metadata)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


async def _load_agent_mention_catalog(db: Any, agent_id: str) -> tuple[AgentConfig, list[MentionDefinition]]:
    """Read the agent row and the mention catalog on one lease.

    Rows are validated and projected after the lease is released, so neither
    model validation nor the provider work that follows holds a connection.
    """
    agent, rows, availability = await _read_agent_mention_rows(db, agent_id)
    return agent, mention_types_from_rows(rows, availability)


async def _read_agent_mention_rows(db: Any, agent_id: str) -> tuple[AgentConfig, list[dict[str, Any]], dict[str, bool]]:
    """The agent row plus the raw, not yet validated mention catalog rows, on one lease."""
    async with db.async_session_factory() as session:
        await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        agent = await _get_agent_mention_config(db, agent_id, session=session)
        rows, availability = await read_mention_type_rows(db, session=session)
    return agent, rows, availability


async def _select_agent_mention_types(
    definitions: list[MentionDefinition], mention_type_keys: list[str] | None
) -> list[MentionDefinition]:
    if mention_type_keys is None:
        return [definition for definition in definitions if definition.is_enabled]

    by_key = {definition.key: definition for definition in definitions}
    missing_keys = [key for key in mention_type_keys if key not in by_key]
    if missing_keys:
        raise HTTPException(status_code=500, detail=f"Agent mention type keys not found: {', '.join(missing_keys)}")
    return [by_key[key] for key in mention_type_keys if by_key[key].is_enabled]


async def _search_definition_options(
    definition: MentionDefinition,
    *,
    q: str,
    limit: int,
    current_user: AuthenticatedPrincipal,
    agent_id: str | None = None,
) -> list[dict[str, Any]]:
    try:
        return await search_mentions(
            definition,
            query=q,
            limit=limit,
            context=MentionSearchContext(current_user=current_user, agent_id=agent_id),
        )
    except MentionSourceUnavailableError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except MentionProviderError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.get("/mention-types", summary="List Mention Types", dependencies=[Depends(get_current_user)])
async def get_mention_types(enabled_only: bool = Query(False)):
    db = await get_database()
    definitions = await list_mention_types(db, enabled_only=enabled_only)
    return [mention_type_to_dict(definition, include_source_config=False) for definition in definitions]


@router.get("/mention-types/providers", summary="List Mention Type Providers", dependencies=[Depends(get_current_user)])
async def get_mention_type_providers():
    get_builtin_mention_definitions()
    return list_provider_metadata()


@router.get(
    "/mention-types/editor-options",
    summary="Get Mention Type Editor Options",
    response_model=MentionTypeEditorOptionsResponse,
    dependencies=[Depends(get_current_user)],
)
def get_mention_type_editor_options() -> MentionTypeEditorOptionsResponse:
    return MentionTypeEditorOptionsResponse(
        allowed_triggers=list(MENTION_TRIGGER_OPTIONS),
        default_trigger=DEFAULT_MENTION_TRIGGER,
    )


async def _list_mention_data_object_catalog(
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
) -> list[MentionDataObject]:
    await _require_mention_type_admin(current_user)
    await set_request_tool_context(current_user=current_user, credentials=credentials)
    try:
        provider = _get_data_object_provider()
    except MentionProviderError as exc:
        return [
            _data_object_catalog_diagnostic(
                code="provider_not_available",
                reason=str(exc),
            )
        ]
    try:
        return await provider.list_data_objects()
    except MentionProviderError as exc:
        return [
            _data_object_catalog_diagnostic(
                code="provider_runtime_error",
                reason=f"The data-object catalog request failed: {exc}",
            )
        ]


@router.get(
    "/mention-types/data-objects",
    summary="List Selectable Mention Data Objects",
    response_model=list[LegacyMentionDataObject],
)
async def get_mention_data_objects(
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(security)],
) -> list[LegacyMentionDataObject]:
    catalog = await _list_mention_data_object_catalog(current_user, credentials)
    return [item for data_object in catalog if (item := _legacy_selectable_data_object(data_object)) is not None]


@router.get(
    "/mention-types/data-objects/catalog",
    summary="List Mention Data Object Catalog Diagnostics",
    response_model=list[MentionDataObject],
)
async def get_mention_data_object_catalog(
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(security)],
) -> list[MentionDataObject]:
    return await _list_mention_data_object_catalog(current_user, credentials)


@router.post(
    "/mention-types/data-objects/preview",
    summary="Preview Mention Data Object",
    response_model=MentionDataObjectPreviewResponse,
)
async def preview_mention_data_object(
    request: Annotated[MentionDataObjectPreviewRequest, Body()],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(security)],
) -> MentionDataObjectPreviewResponse:
    await _require_mention_type_admin(current_user)
    await set_request_tool_context(current_user=current_user, credentials=credentials)
    try:
        provider = _get_data_object_provider()
    except MentionProviderError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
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
        return MentionDataObjectPreviewResponse(
            options=[MentionOption.model_validate(option) for option in options],
            context=context,
        )
    except MentionProviderError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.get("/mention-types/{id_or_key}", summary="Get Mention Type")
async def get_mention_type_details(
    id_or_key: Annotated[str, Path()],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
    include_source_config: Annotated[
        bool,
        Query(description="Include the editable provider configuration for a user-created mention type."),
    ] = False,
) -> dict[str, Any]:
    if include_source_config:
        await _require_mention_type_admin(current_user)
    db = await get_database()
    return await _definition_response(db, id_or_key, include_source_config=include_source_config)


@router.post("/mention-types", summary="Create Mention Type")
async def create_mention_type(
    request: MentionTypeCreateRequest, current_user: AuthenticatedPrincipal = Depends(get_current_user)
):
    await _require_mention_type_admin(current_user)
    candidate = _validate_definition_payload(request)
    await _require_source_available(candidate)
    db = await get_database()
    if await get_mention_type(db, request.key) is not None:
        raise HTTPException(status_code=409, detail=f"Mention type '{request.key}' already exists.")
    row = await db.create_db_mention_type(
        key=request.key,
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
    )
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    return await _definition_response(db, row["id"], include_source_config=True)


@router.patch("/mention-types/{id_or_key}", summary="Update Mention Type")
async def update_mention_type(
    request: MentionTypeUpdateRequest,
    id_or_key: str = Path(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    await _require_mention_type_admin(current_user)
    db = await get_database()
    definition = await get_mention_type(db, id_or_key)
    if definition is None:
        raise HTTPException(status_code=404, detail=f"Mention type '{id_or_key}' not found.")
    _guard_editable_definition(definition)
    candidate = _validate_definition_payload(request, existing_definition=definition)
    if {"provider_key", "source_config"} & request.model_fields_set:
        await _require_source_available(candidate)
    row = await db.update_db_mention_type(
        definition.id,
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
    )
    if not row:
        raise HTTPException(status_code=404, detail=f"Mention type '{id_or_key}' not found.")
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    return await _definition_response(db, definition.id, include_source_config=True)


@router.patch(
    "/mention-types/{id_or_key}/enabled",
    summary="Set Mention Type Availability",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def update_mention_type_availability(
    request: MentionTypeAvailabilityUpdate,
    id_or_key: str = Path(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> None:
    await _require_mention_type_admin(current_user)
    db = await get_database()
    definition = await get_mention_type(db, id_or_key)
    if definition is None:
        raise HTTPException(status_code=404, detail=f"Mention type '{id_or_key}' not found.")
    await db.set_db_mention_type_enabled(definition.key, request.enabled)
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)


@router.delete("/mention-types/{id_or_key}", summary="Delete Mention Type", response_model=MessageResponse)
async def delete_mention_type(
    id_or_key: str = Path(...), current_user: AuthenticatedPrincipal = Depends(get_current_user)
):
    await _require_mention_type_admin(current_user)
    db = await get_database()
    definition = await get_mention_type(db, id_or_key)
    if definition is None:
        raise HTTPException(status_code=404, detail=f"Mention type '{id_or_key}' not found.")
    _guard_user_created_definition(definition)
    await _guard_unreferenced_definition(db, definition)
    await db.delete_db_mention_type(definition.id)
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    return MessageResponse(message=f"Mention type '{definition.key}' deleted.")


@router.get("/mention-types/{id_or_key}/search", summary="Search Mention Type Options")
async def search_mention_type_options(
    request: Request,
    id_or_key: str = Path(...),
    q: str = Query("", max_length=256),
    limit: int = Query(10, ge=1, le=50),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    await set_request_tool_context(current_user=current_user, credentials=credentials)
    await bind_knowledge_base_scope_authority(request, current_user)
    db = await get_database()
    definition = await get_mention_type(db, id_or_key)
    if definition is None or not definition.is_enabled:
        raise HTTPException(status_code=404, detail=f"Mention type '{id_or_key}' not found.")
    return await _search_definition_options(definition, q=q, limit=limit, current_user=current_user)


@router.get("/agents/{id}/mentions/{id_or_key}/search", summary="Search Agent Mention Type Options")
async def search_agent_mention_type_options(
    request: Request,
    id: str = Path(..., description="The agent ID"),
    id_or_key: str = Path(...),
    q: str = Query("", max_length=256),
    limit: int = Query(10, ge=1, le=50),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    await set_request_tool_context(current_user=current_user, credentials=credentials)
    await bind_knowledge_base_scope_authority(request, current_user)
    db = await get_database()
    agent, rows, availability = await _read_agent_mention_rows(db, id)
    # Resolve the requested type first, validating only its own row: an unknown or disabled
    # type is a 404 even when an unrelated tenant row is malformed, as with the single-row lookup.
    definition = resolve_mention_type(rows, availability, id_or_key)
    if definition is None or not definition.is_enabled:
        raise HTTPException(status_code=404, detail=f"Mention type '{id_or_key}' not found.")

    definitions = mention_types_from_rows(rows, availability)
    agent_definition_keys = {
        item.key for item in await _select_agent_mention_types(definitions, _agent_mention_type_keys(agent))
    }
    # Only the requested definition's provider is checked; an unrelated integration cannot fail this search.
    if definition.key not in agent_definition_keys or not await filter_available_mention_definitions([definition]):
        raise HTTPException(status_code=404, detail=f"Mention type '{id_or_key}' not found for agent '{id}'.")

    return await _search_definition_options(
        definition,
        q=q,
        limit=limit,
        current_user=current_user,
        agent_id=id,
    )


@router.get("/agents/{id}/mentions/manifest", summary="Get Agent Mention Manifest")
async def get_agent_mention_manifest(
    id: str = Path(..., description="The agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    await set_request_tool_context(current_user=current_user, credentials=credentials)
    db = await get_database()
    agent, definitions = await _load_agent_mention_catalog(db, id)
    definitions = await filter_available_mention_definitions(
        await _select_agent_mention_types(definitions, _agent_mention_type_keys(agent))
    )
    return {
        "agent_id": id,
        "mention_types": [mention_type_to_dict(definition, include_source_config=False) for definition in definitions],
        "providers": list_provider_metadata(),
    }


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
    if definition is None or not definition.is_enabled:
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
)
async def mention_hover(
    request: Request,
    body: Annotated[MentionResolveRef, Body()],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(security)],
) -> MentionHoverResponse:
    """Detail rows for one mention, fetched when someone hovers its badge.

    Deliberately separate from ``/mentions/resolve``: that call renders every
    badge in a transcript and stays identity-only, while this pulls record
    content for exactly one badge, only once someone asks for it. Values and
    their labels are read live, so a renamed field updates hovers on transcripts
    already written.
    """
    await set_request_tool_context(current_user=current_user, credentials=credentials)
    await bind_knowledge_base_scope_authority(request, current_user)
    db = await get_database()
    definition = await get_mention_type(db, body.type)
    if definition is None or not definition.is_enabled:
        return MentionHoverResponse()

    try:
        provider = get_provider(definition.provider_key)
        hover = await provider.hover(definition, ref_id=body.id)
    except (MentionProviderError, NotImplementedError) as exc:
        logger.warning(f"Mention hover failed for {definition.key} {body.id}: {redact_text(str(exc))}")
        return MentionHoverResponse()

    return MentionHoverResponse(fields=list(hover.fields) if hover else [])


@router.post(
    "/mentions/resolve",
    summary="Resolve Mention Badges",
    response_model=MentionResolveResponse,
)
async def resolve_mentions(
    request: Request,
    body: Annotated[MentionResolveRequest, Body()],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(security)],
) -> MentionResolveResponse:
    """Resolve mention references to their current display identity and behavior.

    This is identity only — the caller gets a name, not the entity's contents —
    so rendering a transcript's badges never pulls channel history or email
    bodies. Anything that no longer exists, or is not visible to this caller,
    comes back ``unavailable`` with no name rather than echoing the id.

    ``icon``, ``icon_color`` and ``drawer`` come from the mention *type*
    definition rather than the persisted tag, so a tenant retitling a drawer or
    recoloring a badge applies retroactively to transcripts already written.
    """
    await set_request_tool_context(current_user=current_user, credentials=credentials)
    await bind_knowledge_base_scope_authority(request, current_user)
    db = await get_database()
    deduped = list({(ref.type, ref.id): ref for ref in body.refs}.values())
    definitions = await list_mention_types(db, enabled_only=False)
    definitions_by_id_or_key = {
        id_or_key: definition for definition in definitions for id_or_key in (definition.id, definition.key)
    }
    semaphore = asyncio.Semaphore(MENTION_RESOLVE_MAX_CONCURRENCY)
    bulk_hydrated: dict[tuple[str, str], Any] = {}
    bulk_groups: dict[tuple[str, int], tuple[MentionDefinition, Any, list[MentionResolveRef]]] = {}
    for ref in deduped:
        definition = definitions_by_id_or_key.get(ref.type)
        if definition is None or not definition.is_enabled:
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
        async with semaphore:
            return await _resolve_one_mention(definitions_by_id_or_key, ref, bulk_hydrated)

    results = await asyncio.gather(*(_resolve_bounded(ref) for ref in deduped))
    return MentionResolveResponse(results=list(results))
