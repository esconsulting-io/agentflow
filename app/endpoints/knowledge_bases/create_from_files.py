"""
KB Creation from File Uploads

Focused endpoint for creating knowledge bases from uploaded files.
Supports individual files and zip archives.
"""

import asyncio
import contextlib
import hashlib
import mimetypes
from pathlib import Path
import shutil
import tempfile
from typing import Any, cast
import uuid

from fastapi import Depends, File, Form, Header, HTTPException, Request, Response, UploadFile, status
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers

from app.api_errors import ApiError, api_error_responses
from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.api_errors import knowledge_base_scope_write_error
from app.endpoints.knowledge_bases.helpers import knowledge_base_binding_target, selected_knowledge_base_operation_scope
from app.endpoints.knowledge_bases.idempotency import require_idempotency_key
from app.endpoints.knowledge_bases.processors import (
    parse_field_alphas,
    parse_json_field,
    parse_kb_metadata_field,
    parse_multi_vector_fields,
    resolve_overlap_percentage,
    validate_kb_animation_type_request,
    validate_kb_config,
    validate_kb_embedding_model,
    validate_kb_icon_request,
)
from app.endpoints.knowledge_bases.response_models import (
    KnowledgeBaseCreateResponse,
    KnowledgeBaseCreationOperationResponse,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from config.settings import DEFAULT_CHUNK_CONTEXT_MODEL
from framework.knowledge.creation_runtime import (
    assign_kb_to_main_agent,
    create_kb_instance,
    generate_and_persist_kb_description,
    process_and_index_kb,
    register_kb_in_registry,
)
from framework.knowledge.kb_lifecycle import delete_kb_resources_by_identity
from framework.knowledge.scope_policy import KnowledgeBaseOwnerError
from framework.knowledge.sources.image_text import default_file_image_text_config
from framework.knowledge.upload_staging import (
    INVALID_ZIP_ARCHIVE_DETAIL,
    MAX_ZIP_COMPRESSION_RATIO,
    SUPPORTED_FILE_TYPES,
    UploadValidationError,
    ZipExtractionError,
    determine_source_type,
    resolve_kb_upload_dir,
    safe_extract_zip,
    save_temp_file,
    save_uploaded_files,
    validate_uploaded_files,
)
from framework.llm.litellm_service import (
    BudgetEnforcementUnavailable,
    BudgetLimitReached,
    LLMRateLimitExceeded,
    RunBudgetReached,
)
from framework.plugins.contracts import PluginProviderUnavailableError
from framework.services.s3_service import TenantStorageNotProvisioned, TenantStorageUnavailable
from framework.services.tenant_llm_service import TenantModelPolicyError
from framework.utils.async_tasks import await_cancellation_safe, fire_and_forget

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


def _accepted_creation_operation_response(
    operation: dict[str, Any],
    *,
    retry_after_seconds: int | None = None,
) -> JSONResponse:
    payload = KnowledgeBaseCreationOperationResponse.model_validate(operation)
    headers = {"Location": f"/api/v1/knowledge-base-operations/{payload.id}"}
    if retry_after_seconds is not None:
        headers["Retry-After"] = str(retry_after_seconds)
    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        headers=headers,
        content=payload.model_dump(mode="json", exclude_none=True),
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
        raise HTTPException(status_code=400, detail="Archive file is empty")
    if len(data_bytes) > MAX_ARCHIVE_BYTES:
        raise HTTPException(status_code=400, detail="Archive file is too large")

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
            logger.warning(f"Failed to process {label}: {e.detail}")
            raise HTTPException(status_code=400, detail="Invalid or unsupported archive") from e
        raise HTTPException(status_code=e.status_code, detail=e.detail) from e
    except OSError as e:
        logger.warning(f"Failed to process {label}: {e}")
        raise HTTPException(status_code=400, detail="Invalid or unsupported archive") from e


def _cleanup_archive_temps(temp_paths: list[str], temp_dirs: list[str]) -> None:
    for path in temp_paths:
        with contextlib.suppress(OSError):
            Path(path).unlink()
    temp_paths.clear()
    for directory in temp_dirs:
        with contextlib.suppress(OSError):
            shutil.rmtree(directory, ignore_errors=True)
    temp_dirs.clear()


def _prepare_durable_source_manifests(
    saved_files: list[str],
    *,
    source_type: str,
    operation_id: uuid.UUID,
    original_filenames: list[str],
    staging_root: Path = Path("uploads/kb_creation_operations"),
) -> tuple[Path, list[Path], list[Any]]:
    from framework.knowledge.creation import ManifestInput
    from framework.services.s3_service import build_s3_key

    staging_root.mkdir(parents=True, exist_ok=True)
    staging_dir = Path(tempfile.mkdtemp(prefix=f"{operation_id}-", dir=staging_root)) / "sources"
    staging_dir.mkdir()
    manifests: list[ManifestInput] = []
    staged_paths: list[Path] = []
    try:
        for index, (source_path, original_name) in enumerate(zip(saved_files, original_filenames, strict=True)):
            source = Path(source_path)
            digest = hashlib.sha256()
            with source.open("rb") as source_file:
                for chunk in iter(lambda: source_file.read(1024 * 1024), b""):
                    digest.update(chunk)
            checksum_sha256 = digest.hexdigest()
            prefix = f"{index:04d}-{checksum_sha256[:16]}-"
            suffix = Path(original_name).suffix
            suffix = _truncate_utf8(suffix, min(32, 255 - len(prefix.encode())))
            stem = original_name[: -len(Path(original_name).suffix)] if Path(original_name).suffix else original_name
            stem = _truncate_utf8(stem, 255 - len(prefix.encode()) - len(suffix.encode()))
            destination = staging_dir / f"{prefix}{stem}{suffix}"
            if source.resolve() != destination.resolve():
                destination.parent.mkdir(parents=True, exist_ok=True)
                source.replace(destination)
            object_key = build_s3_key(
                "temp",
                "kb_creation_operations",
                str(operation_id),
                "sources",
                destination.name,
            )
            staged_paths.append(destination)
            manifests.append(
                ManifestInput(
                    source_type=source_type,
                    # The user's filename, not the randomized saved name: the
                    # manifest describes the request's input, and the request
                    # fingerprint must be stable across identical replays.
                    source_definition={"filename": original_name, "storage": "s3"},
                    object_key=object_key,
                    checksum_sha256=checksum_sha256,
                    media_type=mimetypes.guess_type(destination)[0],
                    size_bytes=destination.stat().st_size,
                )
            )
    except Exception:
        shutil.rmtree(staging_dir.parent, ignore_errors=True)
        raise
    return staging_dir, staged_paths, manifests


def _truncate_utf8(value: str, max_bytes: int) -> str:
    """Fit text in a filesystem component without splitting a UTF-8 code point."""
    encoded = value.encode()
    if len(encoded) <= max_bytes:
        return value
    return encoded[:max_bytes].decode(errors="ignore")


async def _upload_durable_source_manifests(
    *,
    s3_service: Any,
    operation_id: str,
    tenant_id: str,
    staged_paths: list[Path],
    manifests: list[Any],
) -> bool:
    """Upload sources only while this request holds durable custody."""
    from framework.knowledge.creation import (
        RETAINED_INPUT_ALREADY_PRESENT,
        RETAINED_INPUT_UPLOAD_RENEW_SECONDS,
        claim_retained_input_upload,
        finish_retained_input_upload,
        renew_retained_input_upload,
    )

    for staged_path, manifest in zip(staged_paths, manifests, strict=True):
        lease_token = await claim_retained_input_upload(operation_id, tenant_id, manifest.object_key)
        if lease_token == RETAINED_INPUT_ALREADY_PRESENT:
            staged_path.unlink(missing_ok=True)
            continue
        if lease_token is None:
            return False

        async def renew_upload_lease(
            *,
            object_key: str = manifest.object_key,
            upload_lease_token: str = lease_token,
        ) -> None:
            while True:
                await asyncio.sleep(RETAINED_INPUT_UPLOAD_RENEW_SECONDS)
                try:
                    renewed = await renew_retained_input_upload(
                        operation_id,
                        tenant_id,
                        object_key,
                        upload_lease_token,
                    )
                except Exception:  # noqa: BLE001 - transient DB faults must not abandon executor custody
                    logger.warning(
                        f"Failed to renew retained-input upload lease; operation={operation_id}, key={object_key}"
                    )
                    continue
                if not renewed:
                    return

        renewal_task = asyncio.create_task(renew_upload_lease())
        settlement_delegated = False
        executor_settled = True
        try:
            try:
                upload_args = (
                    str(staged_path),
                    "temp",
                    "kb_creation_operations",
                    operation_id,
                    "sources",
                    staged_path.name,
                )
                upload_kwargs = {"metadata": {"operation_id": operation_id, "ownership": "retained_input"}}
                start_file_upload = getattr(s3_service, "start_file_upload", None)
                await_file_upload = getattr(s3_service, "await_file_upload", None)
                if callable(start_file_upload) and callable(await_file_upload):
                    pending_upload = start_file_upload(*upload_args, **upload_kwargs)
                    try:
                        uploaded_key = await cast(Any, await_file_upload)(pending_upload)
                    except (Exception, asyncio.CancelledError):

                        async def settle_abandoned_upload(
                            *,
                            upload: Any = pending_upload,
                            storage: Any = s3_service,
                            lease_renewal: asyncio.Task[None] = renewal_task,
                            object_key: str = manifest.object_key,
                            upload_lease_token: str = lease_token,
                        ) -> None:
                            async def wait_for_executor() -> None:
                                await upload.completion

                            try:
                                with contextlib.suppress(Exception, asyncio.CancelledError):
                                    await await_cancellation_safe(wait_for_executor())
                            finally:
                                outcome_known = upload.completion.done() and not upload.completion.cancelled()
                                executor_succeeded = outcome_known and upload.completion.exception() is None
                                lease_renewal.cancel()
                                with contextlib.suppress(asyncio.CancelledError):
                                    await lease_renewal
                                retry_delay = 0.25
                                while True:
                                    try:
                                        accepted = await finish_retained_input_upload(
                                            operation_id,
                                            tenant_id,
                                            object_key,
                                            upload_lease_token,
                                            succeeded=executor_succeeded,
                                            executor_settled=outcome_known,
                                        )
                                    except Exception:  # noqa: BLE001 - custody verdict must survive transient DB faults
                                        logger.warning(
                                            "Failed to settle retained-input upload custody; "
                                            f"operation={operation_id}, key={object_key}"
                                        )
                                        await asyncio.sleep(retry_delay)
                                        retry_delay = min(retry_delay * 2, 30.0)
                                        continue
                                    if accepted is False and executor_succeeded:
                                        try:
                                            await storage.delete_file(object_key)
                                        except Exception:  # noqa: BLE001 - recheck custody before retrying deletion
                                            logger.warning(
                                                "Failed to delete rejected late KB source upload; "
                                                f"operation={operation_id}, key={object_key}"
                                            )
                                            await asyncio.sleep(retry_delay)
                                            retry_delay = min(retry_delay * 2, 30.0)
                                            continue
                                    break

                        fire_and_forget(
                            settle_abandoned_upload(),
                            description=f"settle abandoned KB source upload {operation_id}",
                        )
                        settlement_delegated = True
                        raise
                else:
                    # Keep compatibility with lightweight test doubles and
                    # third-party storage implementations.
                    try:
                        uploaded_key = await s3_service.upload_file(*upload_args, **upload_kwargs)
                    except (TimeoutError, asyncio.CancelledError):
                        executor_settled = False
                        raise
            finally:
                if not settlement_delegated:
                    renewal_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await renewal_task
            if uploaded_key != manifest.object_key:
                await s3_service.delete_file(uploaded_key)
                raise RuntimeError("Source staging returned an unexpected object key")
        except (Exception, asyncio.CancelledError):
            if not settlement_delegated:
                await finish_retained_input_upload(
                    operation_id,
                    tenant_id,
                    manifest.object_key,
                    lease_token,
                    succeeded=False,
                    executor_settled=executor_settled,
                )
            raise
        accepted = await finish_retained_input_upload(
            operation_id,
            tenant_id,
            manifest.object_key,
            lease_token,
            succeeded=True,
        )
        if accepted is False:
            await s3_service.delete_file(manifest.object_key)
            staged_path.unlink(missing_ok=True)
            return False
        if accepted is None:
            staged_path.unlink(missing_ok=True)
            return False
        staged_path.unlink(missing_ok=True)
    return True


async def _transition_failed_staging_operation(
    operation: dict[str, Any],
    *,
    tenant_id: str,
    diagnostic_ref: str,
) -> dict[str, Any]:
    """Move a durable staging operation into immediate, pollable cleanup."""
    from framework.knowledge.creation import compensate_operation, fail_operation

    try:
        failed_operation = await fail_operation(
            operation["id"],
            tenant_id,
            category="source_unavailable",
            diagnostic_ref=diagnostic_ref,
            retain_inputs=False,
            expected_status="staging",
        )
    except Exception:  # noqa: BLE001 - preserve the pollable operation on lifecycle infrastructure failure
        logger.exception(f"Failed to record KB staging failure; diagnostic_ref={diagnostic_ref}")
        return operation

    if failed_operation["status"] != "cleanup_pending":
        return failed_operation
    try:
        return await compensate_operation(operation["id"], tenant_id)
    except Exception:  # noqa: BLE001 - preserve the recorded failure when compensation must be retried
        logger.exception(f"Failed to compensate KB staging failure; diagnostic_ref={diagnostic_ref}")
        return failed_operation


@router.post(
    "",
    status_code=201,
    response_model=KnowledgeBaseCreateResponse,
    response_model_exclude_none=True,
    responses={
        202: {"model": KnowledgeBaseCreationOperationResponse, "description": "Creation operation accepted"},
        **api_error_responses(400, 503),
    },
)
async def create_kb_from_files(
    request: Request,
    response: Response,
    files: list[UploadFile] = File(...),
    archive: UploadFile | None = File(None),
    archive_bytes: bytes | None = File(None),
    # Basic configuration
    name: str = Form(...),
    description: str = Form(""),
    tags: str = Form(""),
    group: str = Form("Knowledge Bases"),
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
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
):
    """
    Create knowledge base from uploaded files.

    Supports:
    - Individual files (PDF, DOCX, TXT, MD, etc.)
    - Zip archives (automatically extracted)
    - Multiple file uploads

    Returns KB immediately with optional async enrichment queued in background.
    """
    from framework.knowledge.creation import creation_operations_enabled

    operations_enabled = creation_operations_enabled()
    selected_scope_path, current_user = await selected_knowledge_base_operation_scope(request, current_user)
    if selected_scope_path is not None and not operations_enabled:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Scoped knowledge-base creation requires durable creation operations.",
        )
    if operations_enabled:
        idempotency_key = require_idempotency_key(idempotency_key)
    target_kb_id = uuid.uuid4()
    upload_staging_id = uuid.uuid4() if operations_enabled else target_kb_id

    opened_archive_files: list[Any] = []
    archive_temp_paths: list[str] = []
    archive_temp_dirs: list[str] = []
    kb: Any | None = None
    retry_after_seconds: int | None = None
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
            owner_scope=selected_scope_path[-1] if selected_scope_path is not None else None,
        )
        await validate_kb_embedding_model(embedding_model, current_user.tenant_name)

        # Process uploaded files and archives
        all_files: list[UploadFile] = []

        # Handle individual files
        if files:
            for file_obj in files:
                # Handle zip files
                if (file_obj.filename or "").lower().endswith(".zip"):
                    try:
                        zip_bytes = await file_obj.read()
                    except OSError as e:
                        logger.warning(f"Error handling file '{getattr(file_obj, 'filename', 'unknown')}': {e}")
                        raise HTTPException(
                            status_code=400,
                            detail=f"Failed to read uploaded file '{file_obj.filename or 'unknown'}'",
                        ) from e
                    await _append_archive_bytes(
                        zip_bytes,
                        all_files=all_files,
                        opened_archive_files=opened_archive_files,
                        temp_paths=archive_temp_paths,
                        temp_dirs=archive_temp_dirs,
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
                    logger.warning(f"Error reading uploaded archive '{getattr(archive, 'filename', 'unknown')}': {e}")
                    raise HTTPException(status_code=400, detail="Failed to read uploaded archive") from e

            await _append_archive_bytes(
                data_bytes,
                all_files=all_files,
                opened_archive_files=opened_archive_files,
                temp_paths=archive_temp_paths,
                temp_dirs=archive_temp_dirs,
                label="archive",
            )

        # Validate files
        if not all_files:
            raise HTTPException(status_code=400, detail="No files provided. Upload at least one file or archive.")

        await validate_uploaded_files(all_files)

        file_source_config: dict[str, Any] = {}
        if any(Path(cast(str, file_obj.filename)).suffix.lower() == ".pdf" for file_obj in all_files):
            try:
                image_text_config = await default_file_image_text_config(current_user.tenant_name)
            except TenantModelPolicyError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            file_source_config = {"file": {"image_text": image_text_config.model_dump()}}

        # Save uploaded files
        saved_files = await save_uploaded_files(
            all_files,
            tenant=current_user.tenant_name,
            kb_id=str(upload_staging_id),
        )
        _close_files(opened_archive_files)
        _cleanup_archive_temps(archive_temp_paths, archive_temp_dirs)
        source_type = determine_source_type(saved_files)

        from framework.knowledge.creation import (
            CreationConflictError,
            CreationLimitError,
            begin_operation_with_status,
            compensate_operation,
            finalize_staging_operation,
            get_operation,
        )

        if operations_enabled:
            operation_id = uuid.uuid5(uuid.NAMESPACE_URL, f"{current_user.tenant_name}:kb-create:{idempotency_key}")
            staging_dir, staged_paths, manifests = _prepare_durable_source_manifests(
                saved_files,
                source_type=source_type,
                operation_id=operation_id,
                original_filenames=[cast(str, file_obj.filename) for file_obj in all_files],
            )
            shutil.rmtree(
                resolve_kb_upload_dir(tenant=current_user.tenant_name, kb_id=str(upload_staging_id)),
                ignore_errors=True,
            )
            settings = {
                "name": name,
                "description": description,
                "source_type": source_type,
                "tags_list": tags_list,
                "group": group,
                "icon": icon,
                "icon_color": icon_color,
                "animation_type": animation_type,
                "chunk_size": chunk_size,
                "overlap_percentage": overlap_percentage,
                "chunking_strategy": chunking_strategy,
                "embedding_model": embedding_model,
                "vector_db_type": vector_db_type,
                "kb_meta": kb_meta,
                "chunk_context_model": chunk_context_model,
                "enable_llm_enrichment": enable_llm_enrichment,
                "enrichment_schema": parsed_enrichment_schema,
                "multi_vector_fields": fields_list,
                "reranker_model": reranker_model,
                "default_title_alpha": default_title_alpha,
                "default_field_alphas_map": default_field_alphas_map,
                "is_public": True,
                "created_by_user_id": current_user.user_id,
            }
            try:
                from framework.services.s3_service import get_s3_service

                assert idempotency_key is not None
                s3_service = get_s3_service(current_user.tenant_name)
                # Refuse to accept retained inputs when the bucket policy
                # cannot keep them for the advertised retry window.
                await s3_service.validate_temporary_object_retention()
                operation, operation_created = await begin_operation_with_status(
                    tenant_id=current_user.tenant_name,
                    actor_id=current_user.user_id,
                    idempotency_key=idempotency_key,
                    name=name,
                    source_type="archive" if archive is not None or archive_bytes is not None else "files",
                    settings=settings,
                    source_processing_config=file_source_config,
                    manifests=manifests,
                    runtime_context={
                        "tenant_id": current_user.tenant_name,
                        "knowledge_base_binding": knowledge_base_binding_target(selected_scope_path),
                        "budget_context": (
                            current_user.runtime_budget_context.model_dump(
                                mode="json",
                                by_alias=True,
                                exclude_none=True,
                            )
                            if current_user.runtime_budget_context is not None
                            else None
                        ),
                    },
                    operation_id=operation_id,
                )
                if operation["status"] == "staging":
                    try:
                        upload_accepted = await _upload_durable_source_manifests(
                            s3_service=s3_service,
                            operation_id=operation["id"],
                            tenant_id=current_user.tenant_name,
                            staged_paths=staged_paths,
                            manifests=manifests,
                        )
                        if not upload_accepted:
                            operation = await get_operation(operation["id"], current_user.tenant_name)
                            if operation["status"] == "staging":
                                retry_after_seconds = 2
                        else:
                            operation = await finalize_staging_operation(
                                operation_id=operation["id"],
                                tenant_id=current_user.tenant_name,
                                actor_id=current_user.user_id,
                                manifests=manifests,
                            )
                            if operation["status"] == "cleanup_pending":
                                operation = await compensate_operation(operation["id"], current_user.tenant_name)
                    except Exception:  # noqa: BLE001 - all post-commit staging failures enter the durable lifecycle
                        diagnostic_ref = uuid.uuid4().hex
                        logger.exception(f"KB source staging failed; diagnostic_ref={diagnostic_ref}")
                        if operation_created:
                            operation = await _transition_failed_staging_operation(
                                operation,
                                tenant_id=current_user.tenant_name,
                                diagnostic_ref=diagnostic_ref,
                            )
                        else:
                            try:
                                operation = await get_operation(operation["id"], current_user.tenant_name)
                            except Exception:  # noqa: BLE001 - preserve the accepted replay response on read failure
                                logger.exception(
                                    "Failed to refresh KB creation replay after upload error; "
                                    f"diagnostic_ref={diagnostic_ref}"
                                )
                            if operation["status"] == "staging":
                                retry_after_seconds = 2
            except CreationConflictError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except CreationLimitError as exc:
                raise HTTPException(status_code=429, detail=str(exc)) from exc
            except (PluginProviderUnavailableError, KnowledgeBaseOwnerError) as exc:
                raise knowledge_base_scope_write_error(exc) from exc
            finally:
                shutil.rmtree(staging_dir.parent, ignore_errors=True)
            return _accepted_creation_operation_response(operation, retry_after_seconds=retry_after_seconds)

        # Create KB instance
        kb = create_kb_instance(
            name=name,
            description=description,
            source_paths=saved_files,
            source_type=source_type,
            # Chunk context
            chunk_context_model=chunk_context_model,
            # Basic config
            tags_list=tags_list,
            group=group,
            icon=icon,
            icon_color=icon_color,
            animation_type=animation_type,
            chunk_size=chunk_size,
            overlap_percentage=overlap_percentage,
            chunking_strategy=chunking_strategy,
            embedding_model=embedding_model,
            vector_db_type=vector_db_type,
            kb_meta=kb_meta,
            # Enrichment
            enrichment_schema=parsed_enrichment_schema,
            # Multi-vector
            multi_vector_fields=fields_list,
            default_title_alpha=default_title_alpha,
            default_field_alphas_map=default_field_alphas_map,
            # Reranking
            reranker_model=reranker_model,
            is_public=True,
            created_by_user_id=current_user.user_id,
            tenant=current_user.tenant_name,
            source_config=file_source_config,
            owner_scope=selected_scope_path[-1] if selected_scope_path is not None else None,
            kb_id=str(target_kb_id),
        )

        # Persist and index the KB (S3 upload + chunking + enrichment + embedding + vector storage)
        # Enrichment happens during chunking if enabled (cached, async)
        await process_and_index_kb(kb, original_filenames=[cast(str, file_obj.filename) for file_obj in all_files])

        # Register in runtime registry and assign to MainAgent
        await register_kb_in_registry(kb)
        await assign_kb_to_main_agent(kb.id)
        from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache

        invalidate_tenant_prompt_block_cache(current_user.tenant_name)

        # Auto-generate description in the background so the POST returns
        # immediately. The KB row already exists at this point — the task
        # just patches ``description`` once the LLM call returns, and
        # ``fire_and_forget`` owns lifecycle and error logging.
        if enable_llm_enrichment and not description.strip():
            from framework.utils.async_tasks import fire_and_forget

            fire_and_forget(
                generate_and_persist_kb_description(
                    kb,
                    file_names=saved_files,
                    tenant_id=current_user.tenant_name,
                    budget_context=current_user.runtime_budget_context,
                ),
                description=f"kb-description-gen kb_id={kb.id}",
            )

        logger.info(f"Created KB '{name}' from {len(saved_files)} files")

        return {
            "message": f"Knowledge base '{name}' created successfully",
            "id": kb.id,
            "name": name,
            "status": "completed",
            "configuration": kb.to_dict(),
            "source_type": source_type,
        }

    except (HTTPException, UploadValidationError):
        raise
    except Exception as e:
        if not isinstance(e, (ApiError, PluginProviderUnavailableError, KnowledgeBaseOwnerError)):
            logger.error(f"Error creating KB '{name}' from files: {e}", exc_info=True)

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

        # Cleanup on error
        try:
            dir_path = resolve_kb_upload_dir(
                tenant=current_user.tenant_name,
                kb_id=str(upload_staging_id),
            )
            if dir_path.exists():
                shutil.rmtree(dir_path, ignore_errors=True)
        except OSError as cleanup_error:
            logger.warning(f"Failed to cleanup directory {dir_path}: {cleanup_error}")

        # Operational failures with dedicated API mappings (429/503 handlers in
        # app/asgi.py) must keep their identity after cleanup — masking them as
        # a generic 500 hid the root cause from operators during live testing.
        if isinstance(e, (ApiError, *_OPERATIONAL_API_ERRORS)):
            raise
        if isinstance(e, (PluginProviderUnavailableError, KnowledgeBaseOwnerError)):
            raise knowledge_base_scope_write_error(e) from e

        raise HTTPException(status_code=500, detail="Error creating knowledge base") from e
    finally:
        _close_files(opened_archive_files)
        _cleanup_archive_temps(archive_temp_paths, archive_temp_dirs)
