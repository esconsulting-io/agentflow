import copy
from datetime import datetime
from typing import Annotated, Any, Self
from urllib.parse import urlparse

from fastapi import Depends, Request, status
from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator, model_validator

from agentflow_core.agent_tool_requirements import RequiredToolError
from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.authorization import RESOURCE_ACCESS, authorize
from agentflow_core.app.endpoints.knowledge_bases import logger, router
from agentflow_core.app.endpoints.knowledge_bases.api_errors import (
    KnowledgeBaseNotFound,
    knowledge_base_scope_write_errors,
    require_knowledge_base_admin,
)
from agentflow_core.app.endpoints.knowledge_bases.authorization import (
    KnowledgeBaseIdPath,
    get_authorized_kb_from_database,
)
from agentflow_core.app.endpoints.knowledge_bases.list_get import knowledge_base_detail
from agentflow_core.app.endpoints.knowledge_bases.processors import (
    MAX_KB_CHUNK_SIZE,
    MAX_KB_CRAWL_DELAY_SECONDS,
    MAX_KB_CRAWL_DEPTH,
    MAX_KB_CRAWL_PAGES,
    MIN_KB_CHUNK_SIZE,
    validate_kb_animation_type,
)
from agentflow_core.app.endpoints.knowledge_bases.response_models import KnowledgeBaseDetail
from agentflow_core.app.endpoints.shared import invalidate_tenant_runtime_caches
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.catalog_authoring.content_catalog_store import ContentCatalogStore
from agentflow_core.citations.document_source import FILE_SOURCE_TYPES
from agentflow_core.database.connection import get_database
from agentflow_core.document_parsing.image_text_policy import ImageTextConfig
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.knowledge import kb_registry
from agentflow_core.knowledge.icon_contract import validate_kb_icon
from agentflow_core.knowledge.index_state import reindex_required_change
from agentflow_core.knowledge.kb_config import TextSearchConfiguration
from agentflow_core.knowledge.kb_persistence import (
    KnowledgeBaseChanged,
    build_kb_config_dict,
    config_changes,
    update_knowledge_base_row,
)
from agentflow_core.knowledge.knowledge_base import KnowledgeBase
from agentflow_core.knowledge_errors import KnowledgeBaseQuarantinedError
from agentflow_core.llm.operation_catalog import SUPPORTED_RERANK_MODEL_IDS
from agentflow_core.llm.tenant_model_policy import TenantModelPolicyError
from agentflow_core.llm.tenant_resolution import resolve_tenant_model
from agentflow_core.prompts.block_registry import invalidate_tenant_prompt_block_cache
from agentflow_core.security.url_safety import UnsafeUrlError, assert_url_fetch_allowed
from agentflow_core.utils.validation import is_exact_str


def _canonical_website_url_for_compare(value: str) -> tuple[str, str, int | None, str, str] | None:
    parsed = urlparse(value.strip())
    if not parsed.scheme or not parsed.hostname:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    host = parsed.hostname.rstrip(".").lower()
    default_port = 443 if scheme == "https" else 80 if scheme == "http" else None
    normalized_port = None if port == default_port else port
    path = "" if parsed.path in {"", "/"} else parsed.path
    return scheme, host, normalized_port, path, parsed.query


class UpdateKnowledgeBaseRequest(BaseModel):
    """Body for ``PATCH /knowledge-bases/{knowledge_base_id}``.

    Every field is optional. ``available`` pauses or resumes the KB in the catalog and requires a tenant admin; it
    may not be null. For the other scalar fields, a value updates the field and ``null`` or omission leaves it
    unchanged. These fields tell "sent" (``model_fields_set``) from "omitted": ``chunk_size`` (``null`` selects auto
    sizing), ``include_patterns`` / ``exclude_patterns`` (``null`` and ``[]`` both clear the patterns),
    ``image_text`` (``null`` disables image extraction) and ``reranker_model`` (``null`` disables reranking).
    """

    model_config = ConfigDict(extra="forbid")

    available: bool | None = Field(default=None, strict=True, description="Catalog availability (tenant admin)")
    description: str | None = None
    tags: list[str] | None = None
    group: str | None = None
    icon: StrictStr | None = None
    icon_color: str | None = None
    animation_type: str | None = None
    chunk_size: int | None = Field(
        default=None,
        ge=MIN_KB_CHUNK_SIZE,
        le=MAX_KB_CHUNK_SIZE,
        description=(
            "Uniform chunk size override. Send null to switch to auto sizing "
            "(each file's per-document-type default applies); omit the field to leave the value unchanged."
        ),
    )
    overlap_percentage: float | None = Field(default=None, ge=0.0, lt=1.0, allow_inf_nan=False)
    image_text: ImageTextConfig | None = Field(
        default=None,
        description="Pinned file-image extraction policy. Null disables image extraction; omit to leave unchanged.",
    )
    text_search_config: TextSearchConfiguration | None = Field(
        default=None, description="Keyword dictionary. English is the default; a change updates its SQL index only."
    )
    reranker_model: StrictStr | None = Field(
        default=None,
        description=(
            "Pinned rerank model. Null disables reranking; omit to leave unchanged. Does not require reindexing."
        ),
    )

    @field_validator("reranker_model")
    @classmethod
    def _reranker_is_supported(cls, value: str | None) -> str | None:
        if value is not None and value not in SUPPORTED_RERANK_MODEL_IDS:
            raise ValueError("Choose a supported rerank model")
        return value

    website_url: str | None = None
    max_crawl_depth: int | None = Field(default=None, ge=0, le=MAX_KB_CRAWL_DEPTH)
    max_crawl_pages: int | None = Field(default=None, ge=1, le=MAX_KB_CRAWL_PAGES)
    crawl_delay: float | None = Field(default=None, ge=0, le=MAX_KB_CRAWL_DELAY_SECONDS, allow_inf_nan=False)
    include_patterns: list[str] | None = None
    exclude_patterns: list[str] | None = None

    @field_validator("website_url", mode="after")
    @classmethod
    def _website_url_is_exact(cls, value: str | None) -> str | None:
        if value is not None and not is_exact_str(value):
            raise ValueError("website_url must be a non-empty URL without surrounding whitespace")
        return value

    @field_validator("icon", mode="after")
    @classmethod
    def _icon_is_canonical(cls, value: str | None) -> str | None:
        return validate_kb_icon(value)

    @field_validator("animation_type", mode="after")
    @classmethod
    def _animation_type_is_supported(cls, value: str | None) -> str | None:
        return validate_kb_animation_type(value)

    @field_validator("include_patterns", "exclude_patterns", mode="after")
    @classmethod
    def _patterns_are_exact(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and any(not item or item != item.strip() for item in value):
            raise ValueError("patterns must be non-empty strings without surrounding whitespace")
        return value

    @model_validator(mode="after")
    def _available_is_not_null(self) -> Self:
        if "available" in self.model_fields_set and self.available is None:
            raise ValueError("available must be true or false")
        return self


@router.patch(
    "/{knowledge_base_id}",
    summary="Update a knowledge base",
    response_model=KnowledgeBaseDetail,
    responses=api_error_responses(400, 403, 404, 409, 422, 503),
    dependencies=[authorize(RESOURCE_ACCESS)],
)
async def update_knowledge_base(
    request: Request,
    knowledge_base_id: KnowledgeBaseIdPath,
    body: UpdateKnowledgeBaseRequest,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
) -> KnowledgeBaseDetail:
    """Change the sent settings; allowed while a refresh or reindex job runs.

    409 ``knowledge_base_changed`` means another write committed between this request's read and its write; nothing
    was changed, and the client reloads the knowledge base and retries.
    """
    kb_id = str(knowledge_base_id)
    sent = body.model_fields_set
    if "available" in sent:
        await require_knowledge_base_admin(
            current_user, "Tenant admin permission required to change knowledge base availability."
        )
    kb = await get_authorized_kb_from_database(kb_id, current_user, request=request, write=True, management=True)
    read_at = kb.updated_at
    config_before = copy.deepcopy(build_kb_config_dict(kb))
    description_before = kb.description

    await _validate_requested_models(kb, body, sent, current_user)
    updated_fields: list[str] = []
    changed_indexing_settings = _apply_display_and_indexing_settings(kb, body, sent, updated_fields)
    if _WEBSITE_FIELDS & sent:
        await _apply_website_settings(kb, body, sent, updated_fields)
    if changed_indexing_settings and kb.source_type == "website":
        _require_website_refresh(kb, changed_indexing_settings)

    if body.text_search_config is not None:
        kb.settings.text_search_config = body.text_search_config
        updated_fields.append("text_search_config")

    if "reranker_model" in sent:
        kb.reranker_model = body.reranker_model
        updated_fields.append("reranker_model")

    await _write_knowledge_base_changes(
        kb,
        kb_id,
        config_before=config_before,
        description_before=description_before,
        read_at=read_at,
        reindex=bool(changed_indexing_settings),
        tenant_name=current_user.tenant_name,
    )
    if "available" in sent:
        await _set_knowledge_base_available(kb, bool(body.available), current_user)

    logger.info(f"Updated knowledge base '{kb_id}': {', '.join(updated_fields)}")
    return await knowledge_base_detail(kb_id, request, current_user)


_WEBSITE_FIELDS = frozenset(
    {
        "website_url",
        "max_crawl_depth",
        "max_crawl_pages",
        "crawl_delay",
        "include_patterns",
        "exclude_patterns",
    }
)


async def _validate_requested_models(
    kb: KnowledgeBase, body: UpdateKnowledgeBaseRequest, sent: set[str], current_user: AuthenticatedPrincipal
) -> None:
    """Reject a sent reranker or image-text model the tenant policy does not allow, before anything changes."""
    if "reranker_model" in sent and body.reranker_model is not None:
        try:
            await resolve_tenant_model(
                current_user.tenant_name, body.reranker_model, principal=current_user, allow_fallback=False
            )
        except TenantModelPolicyError as exc:
            raise _model_not_allowed(exc) from exc
    if "image_text" in sent and (kb.source_type not in FILE_SOURCE_TYPES or body.website_url is not None):
        raise ApiError(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            ErrorCode.KNOWLEDGE_BASE_IMAGE_TEXT_UNSUPPORTED,
            "Image processing settings require a file knowledge base.",
        )

    if "image_text" in sent and body.image_text is not None:
        try:
            await resolve_tenant_model(
                current_user.tenant_name,
                body.image_text.model,
                principal=current_user,
                allow_fallback=False,
                require_vision=True,
            )
        except TenantModelPolicyError as exc:
            raise _model_not_allowed(exc) from exc


def _apply_display_and_indexing_settings(
    kb: KnowledgeBase, body: UpdateKnowledgeBaseRequest, sent: set[str], updated_fields: list[str]
) -> set[str]:
    """Apply display fields and indexing settings; return the indexing settings whose value changed."""
    for field in ("description", "tags", "group", "icon", "icon_color", "animation_type"):
        value = getattr(body, field)
        if value is not None:
            setattr(kb, field, value)
            updated_fields.append(field)
    changed_indexing_settings: set[str] = set()
    if "image_text" in sent:
        source_config = dict(kb.source_config)
        file_config = dict(source_config.get("file", {}))
        policy = body.image_text.model_dump() if body.image_text is not None else None
        if file_config.get("image_text") != policy:
            if policy is None:
                file_config.pop("image_text")
            else:
                file_config["image_text"] = policy
            source_config["file"] = file_config
            kb.source_config = source_config
            changed_indexing_settings.add("image_text")
        updated_fields.append("image_text")
    # ``chunk_size`` sent as null means "switch to auto sizing", so this field
    # keys off ``model_fields_set`` instead of the is-not-None pattern.
    if "chunk_size" in sent:
        if kb.chunk_size != body.chunk_size:
            changed_indexing_settings.add("chunk_size")
        kb.chunk_size = body.chunk_size
        updated_fields.append("chunk_size")
    if body.overlap_percentage is not None:
        if kb.overlap_percentage != body.overlap_percentage:
            changed_indexing_settings.add("overlap_percentage")
        kb.overlap_percentage = body.overlap_percentage
        updated_fields.append("overlap_percentage")
    return changed_indexing_settings


async def _apply_website_settings(
    kb: KnowledgeBase, body: UpdateKnowledgeBaseRequest, sent: set[str], updated_fields: list[str]
) -> None:
    """Apply sent website crawl settings and flag a refresh for any that changed."""
    website_config = dict((kb.source_config or {}).get("website") or {})
    changed_refresh_settings: set[str] = set()

    if body.website_url is not None:
        try:
            safe_url = await assert_url_fetch_allowed(body.website_url)
        except UnsafeUrlError as e:
            raise ApiError(
                status.HTTP_422_UNPROCESSABLE_ENTITY, ErrorCode.KNOWLEDGE_BASE_URL_NOT_ALLOWED, str(e)
            ) from e
        # Re-saving an equivalent root URL (host case difference or a
        # root trailing slash) should not trigger a spurious recrawl.
        # Storage still uses safe_url unchanged.
        current_url = _canonical_website_url_for_compare(kb.source_paths[0]) if kb.source_paths else None
        same_url = current_url is not None and current_url == _canonical_website_url_for_compare(safe_url)
        if kb.source_type != "website" or not same_url:
            changed_refresh_settings.add("website_url")
        kb.source_type = "website"
        kb.source_paths = [safe_url]
        updated_fields.append("website_url")

    for field in ("max_crawl_depth", "max_crawl_pages", "crawl_delay"):
        value = getattr(body, field)
        if value is not None:
            if website_config.get(field) != value:
                changed_refresh_settings.add(field)
            website_config[field] = value
            updated_fields.append(field)
    # A pattern list sent as ``null`` or ``[]`` clears it; an omitted list is unchanged.
    for field in ("include_patterns", "exclude_patterns"):
        if field in sent:
            value = getattr(body, field) or []
            if website_config.get(field) != value:
                changed_refresh_settings.add(field)
            website_config[field] = value
            updated_fields.append(field)

    if changed_refresh_settings:
        website_config["needs_refresh"] = True
        website_config["refresh_required_settings"] = sorted(
            set(website_config.get("refresh_required_settings") or []) | changed_refresh_settings
        )

    kb.source_config = {**(kb.source_config or {}), "website": website_config}


def _require_website_refresh(kb: KnowledgeBase, changed_indexing_settings: set[str]) -> None:
    """Flag a website KB for refresh because an indexing setting changed."""
    source_config = dict(kb.source_config or {})
    website_config = dict(source_config.get("website") or {})
    website_config["needs_refresh"] = True
    changed_settings = set(website_config.get("refresh_required_settings") or [])
    changed_settings.update(changed_indexing_settings)
    website_config["refresh_required_settings"] = sorted(changed_settings)
    source_config["website"] = website_config
    kb.source_config = source_config


async def _write_knowledge_base_changes(
    kb: KnowledgeBase,
    kb_id: str,
    *,
    config_before: dict[str, Any],
    description_before: str | None,
    read_at: datetime,
    reindex: bool,
    tenant_name: str,
) -> None:
    """Write only the keys this request changed, against the row exactly as this request read it.

    The changes were derived from that read (refresh flags, recrawl detection, the processing fingerprint), so a row
    written since is a conflict. A running refresh writes other keys and conflicts only if it commits inside this
    request.
    """
    changes = config_changes(config_before, build_kb_config_dict(kb))
    if reindex:
        changes.update(reindex_required_change())
    description = kb.description if kb.description != description_before else None
    if not changes and description is None:
        return
    try:
        with knowledge_base_scope_write_errors():
            written = await update_knowledge_base_row(
                kb.id, lambda _current: changes, expected_updated_at=read_at, description=description
            )
    except KnowledgeBaseChanged as exc:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.KNOWLEDGE_BASE_CHANGED,
            "This knowledge base changed while your update was being saved. Reload it and try again.",
            {"knowledge_base_id": kb_id},
        ) from exc
    if written is None:
        raise KnowledgeBaseNotFound(kb_id)
    # Catalog-visible fields (description, icon, ...) may have changed,
    # so the rendered `<available_knowledge_bases>` block is stale.
    invalidate_tenant_prompt_block_cache(tenant_name)


def _model_not_allowed(exc: TenantModelPolicyError) -> ApiError:
    return ApiError(status.HTTP_422_UNPROCESSABLE_ENTITY, ErrorCode.KNOWLEDGE_BASE_MODEL_NOT_ALLOWED, str(exc))


async def _set_knowledge_base_available(kb, available: bool, current_user: AuthenticatedPrincipal) -> None:  # noqa: ANN001
    db = await get_database()
    try:
        row = await ContentCatalogStore(db).set_db_knowledge_base_available(kb.id, available)
    except KnowledgeBaseQuarantinedError as exc:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.KNOWLEDGE_BASE_QUARANTINED,
            "Knowledge base is quarantined and requires reviewed ownership recovery before enablement.",
        ) from exc
    except RequiredToolError as exc:
        raise ApiError(status.HTTP_409_CONFLICT, ErrorCode.KNOWLEDGE_BASE_REQUIRED_TOOL_CONFLICT, str(exc)) from exc
    if row is None:
        raise KnowledgeBaseNotFound(kb.id)
    # Always repair caches on a successful retry. A prior request may have
    # committed the value and lost its response before invalidation completed.
    await kb_registry.evict(str(row["id"]), str(row["name"]))
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    await invalidate_tenant_runtime_caches(tools=True, operation="knowledge base availability update")
