"""
KB Creation from File Uploads

Focused endpoint for creating knowledge bases from uploaded files.
Supports individual files and zip archives.
"""

import asyncio
import contextlib
import mimetypes
from pathlib import Path
import shutil
import tempfile
from typing import Annotated, Any, Literal, cast
import uuid

from fastapi import Depends, File, Form, HTTPException, Request, UploadFile, status
from pydantic import ValidationError
from starlette.datastructures import Headers

from agentflow_core.agents.resource_drafts import ResourceDraftAlreadyCreated
from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.authorization import RESOURCE_ACCESS, authorize
from agentflow_core.app.endpoints.knowledge_bases import logger, router
from agentflow_core.app.endpoints.knowledge_bases.api_errors import knowledge_base_scope_write_error
from agentflow_core.app.endpoints.knowledge_bases.authorization import selected_knowledge_base_operation_scope
from agentflow_core.app.endpoints.knowledge_bases.processors import (
    knowledge_base_settings_error,
    parse_field_alphas,
    parse_json_field,
    parse_kb_metadata_field,
    parse_multi_vector_fields,
    resolve_kb_embedding_model,
    resolve_overlap_percentage,
    validate_kb_animation_type_request,
    validate_kb_config,
    validate_kb_icon_request,
)
from agentflow_core.app.endpoints.knowledge_bases.response_models import KnowledgeBaseCreateJobResponse
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.app.resource_draft_context import resource_draft_creation
from agentflow_core.budget.errors import BudgetEnforcementUnavailable, BudgetLimitReached, RunBudgetReached
from agentflow_core.config.settings import DEFAULT_CHUNK_CONTEXT_MODEL
from agentflow_core.database._sqlstate import constraint_name
from agentflow_core.database.errors import ConstraintViolation
from agentflow_core.document_parsing.image_text_policy import PdfRegionImageTextConfig
from agentflow_core.domain_errors import CatalogDraftError
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.knowledge.sources.image_text import default_file_image_text_config
from agentflow_core.knowledge.upload_staging import (
    ARCHIVE_ENTRY_INVALID_DETAIL,
    ARCHIVE_TOO_LARGE_DETAIL,
    INVALID_ZIP_ARCHIVE_DETAIL,
    MAX_ZIP_COMPRESSION_RATIO,
    SUPPORTED_FILE_TYPES,
    UploadValidationError,
    determine_source_type,
    resolve_kb_upload_dir,
    safe_extract_zip,
    save_temp_file,
    save_uploaded_files,
    validate_uploaded_files,
)
from agentflow_core.knowledge_bases.creation_runtime import (
    create_kb_instance,
    generate_and_persist_kb_description,
    insert_file_creation_row,
    prepare_creation_source,
    submit_file_creation_job,
)
from agentflow_core.knowledge_bases.kb_lifecycle import delete_kb_resources_by_identity
from agentflow_core.knowledge_errors import ZipExtractionError
from agentflow_core.llm.litellm_service import LLMRateLimitExceeded
from agentflow_core.llm.tenant_model_policy import TenantModelPolicyError
from agentflow_core.llm.tenant_resolution import resolve_tenant_model
from agentflow_core.plugins.catalog_scope import catalog_owner_path
from agentflow_core.plugins.contracts import PluginProviderUnavailableError
from agentflow_core.plugins.knowledge_scope import KnowledgeBaseOwnerError
from agentflow_core.security.redaction import exception_log_data, redact_text
from agentflow_core.storage.s3_service import TenantStorageNotProvisioned, TenantStorageUnavailable, get_s3_service
from agentflow_core.tenant_models.tenant_llm_service import get_tenant_llm_service
from agentflow_core.utils.async_tasks import await_cancellation_safe, fire_and_forget

MAX_ARCHIVE_BYTES = 25 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 500
MAX_ARCHIVE_UNCOMPRESSED_BYTES = 100 * 1024 * 1024
MAX_ARCHIVE_COMPRESSION_RATIO = MAX_ZIP_COMPRESSION_RATIO

# Failures with dedicated 429/503 handlers in app/asgi.py; the endpoint's
# broad exception handler must re-raise these after cleanup, not mask them.
_OPERATIONAL_API_ERRORS = (
    BudgetEnforcementUnavailable,
    TenantStorageNotProvisioned,
    TenantStorageUnavailable,
    BudgetLimitReached,
    RunBudgetReached,
    LLMRateLimitExceeded,
)


def _append_extracted_archive_files(
    extracted_paths: list[Path],
    *,
    all_files: list[UploadFile],
    opened_archive_files: list[Any],
) -> None:
    for path in extracted_paths:
        mime, _ = mimetypes.guess_type(path)
        fh = open(path, "rb")  # noqa: SIM115
        opened_archive_files.append(fh)
        all_files.append(
            UploadFile(
                file=fh,
                filename=path.name,
                size=path.stat().st_size,
                headers=Headers({"content-type": mime or "application/octet-stream"}),
            )
        )


def _close_files(files: list[Any]) -> None:
    for fh in files:
        with contextlib.suppress(Exception):
            fh.close()
    files.clear()


async def _append_archive_bytes(
    data_bytes: bytes,
    *,
    all_files: list[UploadFile],
    opened_archive_files: list[Any],
    temp_paths: list[str],
    temp_dirs: list[str],
    label: str,
) -> None:
    if not data_bytes:
        raise ApiError(400, ErrorCode.KNOWLEDGE_BASE_ARCHIVE_EMPTY, "Archive file is empty")
    if len(data_bytes) > MAX_ARCHIVE_BYTES:
        raise ApiError(400, ErrorCode.KNOWLEDGE_BASE_ARCHIVE_TOO_LARGE, "Archive file is too large")

    tmp_path = await save_temp_file(data_bytes, suffix=".zip", prefix="kb_")
    temp_paths.append(tmp_path)
    extract_dir = tempfile.mkdtemp(prefix="kb_")
    temp_dirs.append(extract_dir)
    try:
        # A cancelled request waits for extraction to exit so cleanup cannot race its writes.
        extracted_paths = await await_cancellation_safe(
            asyncio.to_thread(
                safe_extract_zip,
                tmp_path,
                extract_dir,
                allowed_extensions=SUPPORTED_FILE_TYPES,
                max_entries=MAX_ARCHIVE_ENTRIES,
                max_total_size=MAX_ARCHIVE_UNCOMPRESSED_BYTES,
                max_compression_ratio=MAX_ARCHIVE_COMPRESSION_RATIO,
            )
        )
        _append_extracted_archive_files(
            extracted_paths,
            all_files=all_files,
            opened_archive_files=opened_archive_files,
        )
    except ZipExtractionError as e:
        if e.detail == INVALID_ZIP_ARCHIVE_DETAIL:
            logger.warning(
                "Failed to process archive",
                event="kb_create.archive.invalid",
                data={
                    "label": label,
                    "error_type": type(e).__name__,
                    "error": redact_text(str(e.detail), max_chars=500),
                },
            )
            raise ApiError(400, ErrorCode.KNOWLEDGE_BASE_ARCHIVE_INVALID, "Invalid or unsupported archive") from e
        logger.warning(
            "Rejected archive", event="kb.archive_rejected", data={"label": label, "reason": redact_text(e.detail)}
        )
        detail = ARCHIVE_TOO_LARGE_DETAIL if e.status_code == 413 else ARCHIVE_ENTRY_INVALID_DETAIL
        raise ApiError(e.status_code, ErrorCode.KNOWLEDGE_BASE_UPLOAD_INVALID, detail) from e
    except OSError as e:
        logger.warning(
            "Failed to process archive",
            event="kb_create.archive.read_failed",
            data={"label": label, **exception_log_data(e)},
        )
        raise ApiError(400, ErrorCode.KNOWLEDGE_BASE_ARCHIVE_INVALID, "Invalid or unsupported archive") from e


def _cleanup_archive_temps(temp_paths: list[str], temp_dirs: list[str]) -> None:
    for path in temp_paths:
        with contextlib.suppress(OSError):
            Path(path).unlink()
    temp_paths.clear()
    for directory in temp_dirs:
        with contextlib.suppress(OSError):
            shutil.rmtree(directory, ignore_errors=True)
    temp_dirs.clear()


@router.post(
    "",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=KnowledgeBaseCreateJobResponse,
    responses=api_error_responses(400, 422, 503),
    openapi_extra={"x-agentflow-heavy-route": True},
    dependencies=[authorize(RESOURCE_ACCESS)],
)
async def create_kb_from_files(
    request: Request,
    files: list[UploadFile] = File(...),
    archive: UploadFile | None = File(None),
    archive_bytes: bytes | None = File(None),
    # Basic configuration
    name: str = Form(...),
    description: str = Form(""),
    tags: str = Form(""),
    group: str = Form("Knowledge Bases"),
    visibility: Annotated[
        Literal["private", "public"],
        Form(description="Private limits reads to the creator and tenant admins. Public allows readers in scope."),
    ] = "private",
    # Appearance
    icon: str | None = Form(None),
    icon_color: str | None = Form(None),
    animation_type: str | None = Form(None),
    # Chunking configuration. ``chunk_size`` omitted/null = auto: each file's
    # per-document-type YAML default size applies; an int overrides uniformly.
    chunk_size: int | None = Form(None),
    overlap_percentage: float = Form(0.15),
    chunk_overlap: int | None = Form(None),
    chunking_strategy: str | None = Form(None),
    embedding_model: str | None = Form(None),
    image_text_model: Annotated[
        str | None,
        Form(
            min_length=1,
            description="PDF vision model ID, auto, native-only for text alone, or omit for the workspace default.",
        ),
    ] = None,
    # Vector DB configuration
    vector_db_type: str = Form("pgvector"),
    # Advanced features
    enable_llm_enrichment: bool = Form(True),
    enrichment_schema: str | None = Form(None),
    chunk_context_model: str | None = Form(DEFAULT_CHUNK_CONTEXT_MODEL),
    reranker_model: str | None = Form(None),
    multi_vector_fields: str | None = Form(None),
    kb_metadata: str | None = Form(None),
    # Multi-vector weights
    default_title_alpha: float | None = Form(None),
    default_field_alphas: str | None = Form(None),
    # Auth - needed for tenant-scoped S3
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """
    Create knowledge base from uploaded files.

    Supports:
    - Individual files (PDF, DOCX, TXT, MD, etc.)
    - Zip archives (automatically extracted)
    - Multiple file uploads

    Stores the originals and queues one ingestion job. The knowledge base is
    inactive until that job succeeds; poll ``GET /batches/{job_id}``. It is
    not assigned to any agent.
    """
    draft_creation = resource_draft_creation(request)
    selected_scope_path, current_user = await selected_knowledge_base_operation_scope(request, current_user)
    creation_scope = selected_scope_path[-1] if selected_scope_path else None
    owner_path = catalog_owner_path(selected_scope_path or ())
    owner_scope = owner_path[-1] if owner_path else None
    budget_context = current_user.runtime_budget_context
    if budget_context is None:
        raise ApiError(
            503,
            ErrorCode.KNOWLEDGE_BASE_CREATION_BUDGET_UNAVAILABLE,
            "Budget context is unavailable for knowledge-base creation.",
        )
    target_kb_id = uuid.uuid4()

    opened_archive_files: list[Any] = []
    archive_temp_paths: list[str] = []
    archive_temp_dirs: list[str] = []
    kb: Any | None = None
    queued = False
    try:
        overlap_percentage = resolve_overlap_percentage(
            chunk_size=chunk_size,
            overlap_percentage=overlap_percentage,
            chunk_overlap=chunk_overlap,
        )

        # Parse cheap request-shape fields before any database-backed validation.
        validate_kb_icon_request(icon)
        validate_kb_animation_type_request(animation_type)
        tags_list = [tag.strip() for tag in tags.split(",") if tag.strip()] if tags else []
        kb_meta = parse_kb_metadata_field(kb_metadata)
        parsed_enrichment_schema = (
            parse_json_field(enrichment_schema, "enrichment_schema") if enable_llm_enrichment else None
        )
        fields_list = parse_multi_vector_fields(multi_vector_fields)
        default_field_alphas_map = parse_field_alphas(default_field_alphas)

        # Validate configuration
        await validate_kb_config(
            name=name,
            description=description,
            chunk_size=chunk_size,
            overlap_percentage=overlap_percentage,
            vector_db_type=vector_db_type,
            chunking_strategy=chunking_strategy,
            owner_scope=owner_scope,
            check_name_uniqueness=draft_creation is None,
        )
        resolved_embedding_model = await resolve_kb_embedding_model(embedding_model, current_user.tenant_name)

        all_files = await _collect_uploaded_files(
            files,
            archive,
            archive_bytes,
            opened_archive_files=opened_archive_files,
            temp_paths=archive_temp_paths,
            temp_dirs=archive_temp_dirs,
        )
        await validate_uploaded_files(all_files)

        file_source_config = await _file_source_config(all_files, current_user, image_text_model)

        # Save uploaded files
        saved_files = await save_uploaded_files(
            all_files,
            tenant=current_user.tenant_name,
            kb_id=str(target_kb_id),
        )
        _close_files(opened_archive_files)
        _cleanup_archive_temps(archive_temp_paths, archive_temp_dirs)
        source_type = determine_source_type(saved_files)

        original_filenames = [cast(str, file_obj.filename) for file_obj in all_files]
        try:
            kb = create_kb_instance(
                name=name,
                description=description,
                tenant=current_user.tenant_name,
                embedding_model=resolved_embedding_model,
                source_paths=[],
                source_type=source_type,
                tags_list=tags_list,
                group=group,
                icon=icon,
                icon_color=icon_color,
                animation_type=animation_type,
                chunk_size=chunk_size,
                overlap_percentage=overlap_percentage,
                chunking_strategy=chunking_strategy,
                kb_meta=kb_meta,
                chunk_context_model=chunk_context_model,
                enrichment_schema=parsed_enrichment_schema,
                multi_vector_fields=fields_list,
                reranker_model=reranker_model,
                default_title_alpha=default_title_alpha,
                default_field_alphas_map=default_field_alphas_map,
                is_public=visibility == "public",
                created_by_user_id=current_user.user_id,
                owner_scope=owner_scope,
                kb_id=str(target_kb_id),
                source_config=file_source_config,
            )
        except ValidationError as exc:
            raise knowledge_base_settings_error(exc) from exc
        # Storage writes are fenced on the live KB row, so it exists before the originals are uploaded.
        await insert_file_creation_row(kb=kb, creation_scope=creation_scope)
        sources = await _upload_creation_sources(kb, saved_files, original_filenames, current_user.tenant_name)
        submission = await submit_file_creation_job(
            kb=kb,
            sources=sources,
            user_id=current_user.user_id,
            tenant_id=current_user.tenant_name,
            budget_context=budget_context,
            draft_creation=draft_creation,
        )
        queued = True

        # The description needs only the file names, so it does not wait for ingestion.
        if enable_llm_enrichment and not description.strip():
            fire_and_forget(
                generate_and_persist_kb_description(
                    kb,
                    file_names=saved_files,
                    tenant_id=current_user.tenant_name,
                    budget_context=budget_context,
                ),
                description=f"kb-description-gen kb_id={kb.id}",
            )

        logger.info(f"Queued KB '{name}' creation from {len(saved_files)} files as job {submission.job_id}")
        return KnowledgeBaseCreateJobResponse(knowledge_base_id=kb.id, job_id=submission.job_id)

    except (HTTPException, UploadValidationError):
        raise
    except Exception as e:
        replacement = await _clean_up_failed_creation(
            e, kb=None if queued else kb, name=name, draft_creation=draft_creation
        )
        if replacement is None:
            raise
        raise replacement from e
    finally:
        _close_files(opened_archive_files)
        _cleanup_archive_temps(archive_temp_paths, archive_temp_dirs)
        # The originals are in storage (or creation failed); the worker never reads this request's local copies.
        shutil.rmtree(
            resolve_kb_upload_dir(tenant=current_user.tenant_name, kb_id=str(target_kb_id)), ignore_errors=True
        )
        if kb is not None:
            await kb.close()


async def _collect_uploaded_files(
    files: list[UploadFile],
    archive: UploadFile | None,
    archive_bytes: bytes | None,
    *,
    opened_archive_files: list[Any],
    temp_paths: list[str],
    temp_dirs: list[str],
) -> list[UploadFile]:
    """Expand uploaded zip files and the archive field into one file list; 400 when nothing was uploaded."""
    all_files: list[UploadFile] = []

    # Handle individual files
    if files:
        for file_obj in files:
            # Handle zip files
            if (file_obj.filename or "").lower().endswith(".zip"):
                try:
                    zip_bytes = await file_obj.read()
                except OSError as e:
                    logger.warning(
                        "Error reading uploaded zip file",
                        event="kb_create.upload.zip_read_failed",
                        data={"filename": getattr(file_obj, "filename", "unknown"), **exception_log_data(e)},
                    )
                    raise ApiError(
                        400,
                        ErrorCode.KNOWLEDGE_BASE_UPLOAD_READ_FAILED,
                        f"Failed to read uploaded file '{file_obj.filename or 'unknown'}'",
                    ) from e
                await _append_archive_bytes(
                    zip_bytes,
                    all_files=all_files,
                    opened_archive_files=opened_archive_files,
                    temp_paths=temp_paths,
                    temp_dirs=temp_dirs,
                    label="zip file",
                )
            else:
                all_files.append(file_obj)

    # Handle archive parameter (alternative zip upload method)
    if archive is not None or archive_bytes is not None:
        data_bytes = b""
        if archive_bytes:
            data_bytes = archive_bytes
        elif archive is not None:
            try:
                data_bytes = await archive.read()
            except OSError as e:
                logger.warning(
                    "Error reading uploaded archive",
                    event="kb_create.upload.archive_read_failed",
                    data={"filename": getattr(archive, "filename", "unknown"), **exception_log_data(e)},
                )
                raise ApiError(
                    400, ErrorCode.KNOWLEDGE_BASE_UPLOAD_READ_FAILED, "Failed to read uploaded archive"
                ) from e

        await _append_archive_bytes(
            data_bytes,
            all_files=all_files,
            opened_archive_files=opened_archive_files,
            temp_paths=temp_paths,
            temp_dirs=temp_dirs,
            label="archive",
        )

    # Validate files
    if not all_files:
        raise ApiError(
            400, ErrorCode.KNOWLEDGE_BASE_FILES_REQUIRED, "No files provided. Upload at least one file or archive."
        )
    return all_files


async def _file_source_config(
    all_files: list[UploadFile], principal: AuthenticatedPrincipal, image_text_model: str | None
) -> dict[str, Any]:
    """Pin verified vision for PDFs only. No policy means native text on every subsequent read."""
    if not any(Path(cast(str, file_obj.filename)).suffix.lower() == ".pdf" for file_obj in all_files):
        return {}
    try:
        if image_text_model is None:
            image_text_model = await get_tenant_llm_service().get_pdf_vision_model(principal.tenant_name)
        if image_text_model == "native-only":
            return {}
        if image_text_model == "auto":
            image_text_config = await default_file_image_text_config(principal.tenant_name)
            if image_text_config is None:
                return {}
        else:
            await resolve_tenant_model(
                principal.tenant_name, image_text_model, principal=principal, allow_fallback=False, require_vision=True
            )
            image_text_config = PdfRegionImageTextConfig(model=image_text_model)
    except TenantModelPolicyError as exc:
        raise ApiError(422, ErrorCode.KNOWLEDGE_BASE_CREATE_INVALID, str(exc)) from exc
    return {"file": {"image_text": image_text_config.model_dump()}}


async def _upload_creation_sources(
    kb: Any, saved_files: list[str], original_filenames: list[str], tenant_name: str
) -> list[Any]:
    """Upload each staged original to storage and return its creation source."""
    storage = get_s3_service(tenant_name)
    sources = []
    for path, filename in zip(saved_files, original_filenames, strict=True):
        source = prepare_creation_source(
            kb_id=kb.id,
            source_path=path,
            original_filename=filename,
            media_type=mimetypes.guess_type(filename)[0],
        )
        stored_key = await storage.upload_kb_file(
            kb_id=kb.id,
            local_file_path=path,
            original_filename=source.original_filename,
            expected_kb_created_at=kb.created_at,
        )
        if stored_key != source.object_key:
            raise ValueError("Source storage returned a different object identity")
        sources.append(source)
    return sources


async def _clean_up_failed_creation(
    e: Exception, *, kb: Any | None, name: str, draft_creation: Any
) -> Exception | None:
    """Log and clean up an unqueued KB after a creation failure.

    Returns the exception to raise from ``e``, or ``None`` when ``e`` itself is re-raised.
    """
    name_conflict = (
        draft_creation is not None
        and isinstance(e, ConstraintViolation)
        and constraint_name(e) in {"uq_knowledge_bases_legacy_name", "uq_knowledge_bases_scoped_name"}
    )
    if not name_conflict and not isinstance(e, (ApiError, PluginProviderUnavailableError, KnowledgeBaseOwnerError)):
        logger.error(f"Error creating KB '{name}' from files: {e}", event="kb_create.from_files.failed", exc_info=True)

    if kb is not None:
        try:
            cleanup_result = await delete_kb_resources_by_identity(
                kb_id=kb.id,
                kb_name=kb.name,
                include_legacy_uploads=False,
            )
            if not cleanup_result.verified:
                logger.error(
                    "Failed file-upload KB creation left cleanup work pending",
                    event="knowledge_base_file_creation_cleanup_incomplete",
                    data={"kb_id": str(kb.id)},
                )
        except Exception:  # noqa: BLE001 - preserve the original creation failure
            logger.error(
                "Could not clean up failed file-upload knowledge base",
                exc_info=not isinstance(e, (ApiError, PluginProviderUnavailableError, KnowledgeBaseOwnerError)),
                event="knowledge_base_file_creation_cleanup_failed",
                data={"kb_id": str(kb.id)},
            )

    # Operational failures with dedicated API mappings (429/503 handlers in
    # app/asgi.py) must keep their identity after cleanup — masking them as
    # a generic 500 hid the root cause from operators during live testing.
    if name_conflict:
        return CatalogDraftError(
            "A knowledge base with this name exists or is being created. Reload the draft before retrying."
        )
    if isinstance(e, (ApiError, CatalogDraftError, ResourceDraftAlreadyCreated, *_OPERATIONAL_API_ERRORS)):
        return None
    if isinstance(e, (PluginProviderUnavailableError, KnowledgeBaseOwnerError)):
        return knowledge_base_scope_write_error(e)

    return ApiError(500, ErrorCode.KNOWLEDGE_BASE_CREATE_FAILED, "Error creating knowledge base")
