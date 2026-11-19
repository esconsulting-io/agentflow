from collections import defaultdict
import json
from pathlib import Path as PathLib
from typing import Annotated, Literal, Self, cast
from urllib.parse import urlparse
from uuid import UUID

from fastapi import Body, Depends, File, Form, HTTPException, Request, UploadFile, status  # type: ignore
from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator, model_validator

from app.api_errors import ApiError, api_error_responses
from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.api_errors import (
    knowledge_base_api_errors,
    knowledge_base_not_found,
    knowledge_base_scope_write_errors,
    require_knowledge_base_admin,
)
from app.endpoints.knowledge_bases.helpers import KnowledgeBaseIdPath, get_authorized_kb_from_database
from app.endpoints.knowledge_bases.list_get import knowledge_base_detail
from app.endpoints.knowledge_bases.processors import (
    MAX_KB_CHUNK_SIZE,
    MAX_KB_CRAWL_DELAY_SECONDS,
    MAX_KB_CRAWL_DEPTH,
    MAX_KB_CRAWL_PAGES,
    MIN_KB_CHUNK_SIZE,
    validate_kb_animation_type,
)
from app.endpoints.knowledge_bases.response_models import KnowledgeBaseDetail, KnowledgeBaseFilesUpdateResponse
from app.endpoints.shared import invalidate_tenant_runtime_caches
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.database.connection import get_database
from framework.knowledge import kb_registry
from framework.knowledge.exceptions import KnowledgeBaseQuarantinedError
from framework.knowledge.icon_contract import validate_kb_icon
from framework.knowledge.source_files import source_custody_exists
from framework.knowledge.sources.image_text import ImageTextConfig
from framework.knowledge.sources.url_safety import UnsafeUrlError, assert_url_fetch_allowed
from framework.knowledge.upload_staging import resolve_kb_upload_dir, resolve_path_under_root
from framework.llm.operation_catalog import SUPPORTED_RERANK_MODEL_IDS
from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache
from framework.services.agent_tool_requirements import RequiredToolError
from framework.services.tenant_llm_service import TenantModelPolicyError, resolve_tenant_model
from framework.utils.datetime_utils import utc_now_naive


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


async def _resolve_remove_targets(kb, names: list[str]) -> list[str]:
    """Resolve user-facing filenames against persisted paths and PGVector document membership."""
    import re

    def _strip_random_prefix(filename: str) -> str:
        m = re.match(r"^[0-9a-fA-F]{8}_(.+)$", filename)
        return m.group(1) if m else filename

    requested: set[str] = set()
    for name in names:
        if not name:
            continue
        requested.add(name)
        filename = PathLib(name).name
        if filename == name:
            requested.add(_strip_random_prefix(filename))

    aliases: defaultdict[str, set[str]] = defaultdict(set)
    indexed_refs: set[str] = set()

    def _add_aliases(value: str, target: str) -> None:
        filename = PathLib(value).name
        for alias in (value, filename, _strip_random_prefix(filename)):
            if not alias:
                continue
            aliases[alias].add(target)

    persisted_source_paths = set(kb.source_paths)
    if kb.vector_db_type == "pgvector":
        for doc_info in await kb.vector_db.list_documents():
            document_id = str(doc_info.get("document_id") or "")
            source_file = str(doc_info.get("source_file") or "")
            s3_key = str(doc_info.get("s3_key") or "")
            # Prefer a target that matches kb.source_paths, since remove_files
            # set-differences against source_paths to drop the file. Returning
            # a document_id here would silently no-op the removal.
            if source_file and source_file in persisted_source_paths:
                target = source_file
            elif s3_key and s3_key in persisted_source_paths:
                target = s3_key
            else:
                target = source_file or s3_key or document_id
            if not target:
                continue
            for key in ("document_id", "source_file", "s3_key"):
                value = doc_info.get(key)
                if value:
                    value_str = str(value)
                    _add_aliases(value_str, target)
                    indexed_refs.add(value_str)

    for source_path in kb.source_paths:
        # Source paths fill gaps for files that are not represented in PGVector yet.
        # Only exact PGVector refs prove the path is already indexed; a shared
        # basename is ambiguous and must remain visible to the resolver.
        if source_path not in indexed_refs:
            _add_aliases(source_path, source_path)

    targets: list[str] = []
    for name in requested:
        matches = aliases.get(name)
        if not matches:
            continue
        if len(matches) > 1:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Ambiguous file name '{name}'. Use an exact document_id, source_file, s3_key, "
                    "or persisted source path."
                ),
            )
        target = next(iter(matches))
        if target not in targets:
            targets.append(target)
    return targets


def _parse_remove_filenames_form(value: str | None) -> list[str]:
    if value is None:
        raise HTTPException(status_code=400, detail="remove_filenames must be a non-empty JSON array.")
    try:
        decoded = json.loads(value)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="remove_filenames must be a non-empty JSON array.") from exc
    if not isinstance(decoded, list) or not decoded:
        raise HTTPException(status_code=400, detail="remove_filenames must be a non-empty JSON array.")

    names: list[str] = []
    for item in decoded:
        if not isinstance(item, str) or not item or item != item.strip():
            raise HTTPException(
                status_code=400,
                detail="remove_filenames entries must be non-empty canonical strings.",
            )
        names.append(item)
    return names


def _validate_kb_update_file_paths(paths_raw: list[str], *, tenant: str, kb_id: str) -> list[str]:
    """Resolve append/replace paths and keep them inside this KB's upload directory."""
    kb_root = resolve_kb_upload_dir(tenant=tenant, kb_id=kb_id)

    validated: list[str] = []
    for raw_path in paths_raw:
        path = PathLib(raw_path)
        # Accept only paths that resolve back under this KB's upload directory.
        resolved = resolve_path_under_root(
            kb_root,
            str(PathLib.cwd() / path) if not path.is_absolute() else str(path),
            detail="Path not allowed for this KB",
        )
        validated.append(str(resolved))
    return validated


def _require_successful_content_update(result: dict, *, path: str) -> None:
    if result.get("status") not in {"added", "skipped"}:
        detail = result.get("message") or "Content update did not complete"
        raise HTTPException(status_code=422, detail=f"Failed to append '{PathLib(path).name}': {detail}")


def _cleanup_failed_uploads(paths: list[str]) -> None:
    """Remove only request-staged files that ingestion did not accept."""
    for path in paths:
        try:
            PathLib(path).unlink(missing_ok=True)
        except OSError as exc:
            logger.warning(f"Failed to remove rejected KB upload '{path}': {exc}")


class UpdateKnowledgeBaseRequest(BaseModel):
    """Body for ``PATCH /knowledge-bases/{knowledge_base_id}``.

    Every field is optional. ``available`` pauses or resumes the KB in the catalog and requires a tenant admin; it
    may not be null. For the other scalar fields, a non-None value means
    "update this field" and ``null`` / omission both mean "leave
    unchanged" — same as the old ``request.get(...) is not None``
    pattern. Exceptions distinguish "field was sent" (via
    ``model_fields_set``) from "field omitted": ``chunk_size``, where
    ``null`` sets auto sizing and omission leaves the value unchanged,
    and ``include_patterns`` / ``exclude_patterns``, where ``null`` and
    ``[]`` both clear the patterns, matching the old
    ``_coerce_pattern_list(None) -> []`` semantic. ``image_text`` uses
    null to disable image extraction and omission to preserve it.
    ``reranker_model`` likewise distinguishes disable from omission.
    Bounds match the previous coerce helpers (``_coerce_int_at_least`` /
    ``_coerce_float_at_least``).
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
    def _website_url_not_blank(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("website_url cannot be empty")
        return stripped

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
    def _strip_pattern_list(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        return [item.strip() for item in value if isinstance(item, str) and item.strip()]

    @model_validator(mode="after")
    def _available_is_not_null(self) -> Self:
        if "available" in self.model_fields_set and self.available is None:
            raise ValueError("available must be true or false")
        return self


class UpdateKnowledgeBaseFilesJsonRequest(BaseModel):
    """Body for ``POST /knowledge-bases/{knowledge_base_id}/update-files-json``."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["append", "replace", "remove"]
    file_paths: list[StrictStr] | None = None
    remove_filenames: list[StrictStr] | None = None

    @field_validator("file_paths", "remove_filenames", mode="after")
    @classmethod
    def _canonical_string_array(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        if not value:
            raise ValueError("must be a non-empty array")
        for item in value:
            if not item or item != item.strip():
                raise ValueError("entries must be non-empty canonical strings")
        return value

    @model_validator(mode="after")
    def _payload_matches_action(self) -> Self:
        if self.action in ("append", "replace"):
            if self.file_paths is None:
                raise ValueError("file_paths is required for append/replace")
            if self.remove_filenames is not None:
                raise ValueError("remove_filenames is only valid for remove")
        elif self.action == "remove":
            if self.remove_filenames is None:
                raise ValueError("remove_filenames is required for remove")
            if self.file_paths is not None:
                raise ValueError("file_paths is only valid for append/replace")
        return self


@router.patch(
    "/{knowledge_base_id}",
    summary="Update a knowledge base",
    response_model=KnowledgeBaseDetail,
    responses=api_error_responses(400, 403, 404, 409, 422, 503),
)
async def update_knowledge_base(
    request: Request,
    knowledge_base_id: KnowledgeBaseIdPath,
    body: UpdateKnowledgeBaseRequest,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
) -> KnowledgeBaseDetail:
    kb_id = str(knowledge_base_id)
    # ``model_fields_set`` lets us distinguish "field was sent" from
    # "field defaulted to None", so callers can intentionally clear a
    # list-typed field by sending [].
    sent = body.model_fields_set
    if "available" in sent:
        await require_knowledge_base_admin(
            current_user, "Tenant admin permission required to change knowledge base availability."
        )
    with knowledge_base_api_errors(kb_id):
        kb = await get_authorized_kb_from_database(kb_id, current_user, request=request, write=True, management=True)

    updated_fields: list[str] = []
    if "reranker_model" in sent and body.reranker_model is not None:
        try:
            await resolve_tenant_model(
                current_user.tenant_name, body.reranker_model, principal=current_user, allow_fallback=False
            )
        except TenantModelPolicyError as exc:
            raise _model_not_allowed(exc) from exc
    if "image_text" in sent and (
        kb.source_type not in {"file", "pdf", "docx", "powerpoint", "excel"} or body.website_url is not None
    ):
        raise ApiError(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "knowledge_base_image_text_unsupported",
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

    for field in ("description", "tags", "group", "icon", "icon_color", "animation_type"):
        value = getattr(body, field)
        if value is not None:
            setattr(kb, field, value)
            updated_fields.append(field)
    # Note: search_type, top_k, similarity_threshold are search-time parameters, not KB properties
    # They are passed to kb.search() method, not stored on the KB instance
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

    website_fields = {
        "website_url",
        "max_crawl_depth",
        "max_crawl_pages",
        "crawl_delay",
        "include_patterns",
        "exclude_patterns",
    }
    if website_fields & sent:
        website_config = dict((kb.source_config or {}).get("website") or {})
        changed_refresh_settings: set[str] = set()

        if body.website_url is not None:
            try:
                safe_url = await assert_url_fetch_allowed(body.website_url)
            except UnsafeUrlError as e:
                raise ApiError(status.HTTP_422_UNPROCESSABLE_ENTITY, "knowledge_base_url_not_allowed", str(e)) from e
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
        # Pattern lists clear when sent as ``null`` or ``[]`` — match the
        # old ``_coerce_pattern_list(None) -> []`` semantic. Use
        # ``model_fields_set`` so ``null`` is "send empty" and an
        # entirely missing key is "leave unchanged".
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

    if changed_indexing_settings:
        source_config = dict(kb.source_config or {})
        source_config["needs_reindex"] = True
        if kb.source_type == "website":
            website_config = dict(source_config.get("website") or {})
            website_config["needs_refresh"] = True
            changed_settings = set(website_config.get("refresh_required_settings") or [])
            changed_settings.update(changed_indexing_settings)
            website_config["refresh_required_settings"] = sorted(changed_settings)
            source_config["website"] = website_config
        kb.source_config = source_config

    if "available" in sent:
        await _set_knowledge_base_available(kb, bool(body.available), current_user)

    if "reranker_model" in sent:
        kb.reranker_model = body.reranker_model
        kb._reranker = None
        updated_fields.append("reranker_model")
    kb.updated_at = utc_now_naive()
    # System-KB rows are seeded without a tenant in their config (see
    # framework/knowledge/system_kbs.py), so an admin edit must backfill it
    # here or save_to_database cannot resolve the tenant S3 bucket.
    if not kb._tenant:
        kb._tenant = current_user.tenant_name

    if updated_fields:
        with knowledge_base_scope_write_errors():
            await kb.save_to_database()
        # Catalog-visible fields (description, icon, ...) may have changed,
        # so the rendered `<available_knowledge_bases>` block is stale.
        invalidate_tenant_prompt_block_cache(current_user.tenant_name)
        logger.info(f"Saved KB '{kb_id}' updates to database: {', '.join(updated_fields)}")

    logger.info(f"Updated knowledge base '{kb_id}': {', '.join(updated_fields)}")
    return await knowledge_base_detail(kb_id, request, current_user)


def _model_not_allowed(exc: TenantModelPolicyError) -> ApiError:
    return ApiError(status.HTTP_422_UNPROCESSABLE_ENTITY, "knowledge_base_model_not_allowed", str(exc))


async def _set_knowledge_base_available(kb, available: bool, current_user: AuthenticatedPrincipal) -> None:  # noqa: ANN001
    db = await get_database()
    try:
        row = await db.set_db_knowledge_base_available(kb.id, available)
    except KnowledgeBaseQuarantinedError as exc:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            "knowledge_base_quarantined",
            "Knowledge base is quarantined and requires reviewed ownership recovery before enablement.",
        ) from exc
    except RequiredToolError as exc:
        raise ApiError(status.HTTP_409_CONFLICT, "knowledge_base_required_tool_conflict", str(exc)) from exc
    if row is None:
        raise knowledge_base_not_found(kb.id)
    # Always repair caches on a successful retry. A prior request may have
    # committed the value and lost its response before invalidation completed.
    await kb_registry.evict(str(row["id"]), str(row["name"]))
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    await invalidate_tenant_runtime_caches(tools=True, operation="knowledge base availability update")


async def _reject_retained_source_update(kb_id: str) -> None:
    if await source_custody_exists(kb_id=UUID(kb_id)):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "retained_source_action_required",
                "message": "Use retained source identities and generations to update these files.",
            },
        )


@router.post(
    "/{knowledge_base_id}/update-files",
    response_model=KnowledgeBaseFilesUpdateResponse,
    responses=api_error_responses(400, 503),
)
async def update_kb_files(
    request: Request,
    knowledge_base_id: KnowledgeBaseIdPath,
    action: str = Form(...),  # append | replace | remove
    files: list[UploadFile] | None = File(None),
    remove_filenames: str | None = Form(None),  # JSON array of basenames
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> KnowledgeBaseFilesUpdateResponse:
    kb = await get_authorized_kb_from_database(str(knowledge_base_id), current_user, request=request, write=True)
    await _reject_retained_source_update(kb.id)

    new_paths: list[str] = []
    if action in ("append", "replace"):
        if not files:
            raise HTTPException(status_code=400, detail="files must contain at least one upload for append/replace.")
        from framework.knowledge.upload_staging import save_uploaded_files, validate_uploaded_files

        await validate_uploaded_files(files)
        saved = await save_uploaded_files(files, tenant=current_user.tenant_name, kb_id=kb.id)
        new_paths.extend(saved)
    elif action == "remove":
        if files:
            raise HTTPException(status_code=400, detail="files is only valid for append/replace.")
    else:
        raise HTTPException(
            status_code=400,
            detail="Invalid action. Use append, replace, or remove.",
        )

    # Set updated_at BEFORE the lifecycle call so the internal
    # ``save_to_database`` inside add_content / replace_files /
    # remove_files persists this timestamp alongside source_paths.
    # Each of those methods already saves on real changes, so an
    # outer save here would be a redundant write.
    kb.updated_at = utc_now_naive()

    if action == "append":
        for index, (path, upload) in enumerate(zip(new_paths, cast(list[UploadFile], files), strict=True)):
            try:
                with knowledge_base_scope_write_errors():
                    result = await kb.add_content(path=path, skip_if_exists=True)
                _require_successful_content_update(result, path=upload.filename or path)
            except Exception:  # noqa: BLE001 - remove rejected request staging, then preserve the ingestion failure
                _cleanup_failed_uploads(new_paths[index:])
                raise
    elif action == "replace":
        try:
            with knowledge_base_scope_write_errors():
                await kb.replace_files(new_paths)
        except Exception:  # noqa: BLE001 - remove rejected request staging, then preserve the replace failure
            _cleanup_failed_uploads(new_paths)
            raise
    elif action == "remove":
        names = _parse_remove_filenames_form(remove_filenames)
        targets = await _resolve_remove_targets(kb, names)
        if not targets:
            raise HTTPException(
                status_code=400,
                detail="No matching files to remove for provided basenames.",
            )
        with knowledge_base_scope_write_errors():
            await kb.remove_files(targets)

    stats = await kb.get_stats()
    return KnowledgeBaseFilesUpdateResponse(
        message=f"KB '{kb.name}' {action} completed",
        action=action,
        files=len(kb.source_paths),
        chunks=stats.get("total_chunks", 0),
        status="completed",
    )


@router.post(
    "/{knowledge_base_id}/update-files-json",
    response_model=KnowledgeBaseFilesUpdateResponse,
    responses=api_error_responses(400, 503),
)
async def update_kb_files_json(
    http_request: Request,
    knowledge_base_id: KnowledgeBaseIdPath,
    request: UpdateKnowledgeBaseFilesJsonRequest = Body(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> KnowledgeBaseFilesUpdateResponse:
    """JSON body variant for file updates.

    Supported bodies:
    - Remove:
      { "action": "remove", "remove_filenames": ["file1.pdf", "file2.txt"] }
    - Append:
      { "action": "append", "file_paths": ["/abs/or/relative/path"] }
    - Replace:
      { "action": "replace", "file_paths": ["/abs/or/relative/path"] }
    """
    kb = await get_authorized_kb_from_database(str(knowledge_base_id), current_user, request=http_request, write=True)
    await _reject_retained_source_update(kb.id)

    # Set updated_at BEFORE the lifecycle call so the internal
    # ``save_to_database`` inside add_content / replace_files /
    # remove_files persists this timestamp alongside source_paths.
    # Each of those methods already saves on real changes, so an
    # outer save here would be a redundant write.
    kb.updated_at = utc_now_naive()

    if request.action == "remove":
        remove_filenames = cast(list[str], request.remove_filenames)
        targets = await _resolve_remove_targets(kb, remove_filenames)
        if not targets:
            raise HTTPException(
                status_code=400,
                detail="No matching files to remove for provided basenames.",
            )
        with knowledge_base_scope_write_errors():
            await kb.remove_files(targets)

    elif request.action in ("append", "replace"):
        file_paths = cast(list[str], request.file_paths)
        validated_paths = _validate_kb_update_file_paths(
            file_paths,
            tenant=current_user.tenant_name,
            kb_id=kb.id,
        )

        if request.action == "append":
            for path in validated_paths:
                with knowledge_base_scope_write_errors():
                    result = await kb.add_content(path=path, skip_if_exists=True)
                _require_successful_content_update(result, path=path)
        else:
            with knowledge_base_scope_write_errors():
                await kb.replace_files(validated_paths)

    stats = await kb.get_stats()
    return KnowledgeBaseFilesUpdateResponse(
        message=f"KB '{kb.name}' {request.action} completed",
        action=request.action,
        files=len(kb.source_paths),
        chunks=stats.get("total_chunks", 0),
        status="completed",
    )
