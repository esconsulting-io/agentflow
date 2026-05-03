"""
KB Creation from File Uploads

Focused endpoint for creating knowledge bases from uploaded files.
Supports individual files and zip archives.
"""

import contextlib
import mimetypes
from pathlib import Path
import shutil
import tempfile
from typing import Any
import zipfile

from fastapi import Depends, File, Form, HTTPException, UploadFile
from starlette.datastructures import Headers

from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.processors import (
    apply_adaptive_chunking_defaults,
    assign_kb_to_main_agent,
    create_kb_instance,
    generate_kb_description_if_missing,
    parse_field_alphas,
    parse_json_field,
    parse_multi_vector_fields,
    process_and_index_kb,
    register_kb_in_registry,
    validate_kb_config,
)
from app.endpoints.knowledge_bases.response_models import KnowledgeBaseCreateResponse
from app.middleware.auth0_middleware import Auth0User, get_current_user
from config.settings import DEFAULT_CHUNK_CONTEXT_MODEL
from framework.knowledge.constants import DEFAULT_CHUNK_SIZE
from framework.utils.file_utils import (
    SUPPORTED_FILE_TYPES,
    determine_source_type,
    save_temp_file,
    save_uploaded_files,
    validate_uploaded_files,
)

MAX_ARCHIVE_BYTES = 25 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 500
MAX_ARCHIVE_UNCOMPRESSED_BYTES = 100 * 1024 * 1024
MAX_ARCHIVE_COMPRESSION_RATIO = 100


def _safe_archive_member_path(extract_dir: str, member_name: str) -> Path:
    target = (Path(extract_dir) / member_name).resolve()
    if not target.is_relative_to(Path(extract_dir).resolve()):
        raise HTTPException(status_code=400, detail=f"Unsafe archive entry path: {member_name}")
    return target


def _validate_archive(zf: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    infos = [info for info in zf.infolist() if not info.is_dir()]
    if len(infos) > MAX_ARCHIVE_ENTRIES:
        raise HTTPException(status_code=400, detail=f"Archive contains too many files (max {MAX_ARCHIVE_ENTRIES})")

    total_uncompressed = sum(info.file_size for info in infos)
    if total_uncompressed > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
        raise HTTPException(
            status_code=400,
            detail=f"Archive is too large after extraction (max {MAX_ARCHIVE_UNCOMPRESSED_BYTES // 1024 // 1024}MB)",
        )

    for info in infos:
        if Path(info.filename).is_absolute() or ".." in Path(info.filename).parts:
            raise HTTPException(status_code=400, detail=f"Unsafe archive entry path: {info.filename}")
        if info.compress_size == 0 and info.file_size > 0:
            raise HTTPException(status_code=400, detail=f"Archive entry has invalid compressed size: {info.filename}")
        if info.compress_size > 0 and info.file_size / info.compress_size > MAX_ARCHIVE_COMPRESSION_RATIO:
            raise HTTPException(
                status_code=400, detail=f"Archive entry has suspicious compression ratio: {info.filename}"
            )
    return infos


def _append_zip_uploads(
    *,
    zip_path: str,
    extract_dir: str,
    all_files: list[UploadFile],
    opened_archive_files: list[Any],
) -> None:
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in _validate_archive(zf):
            ext = Path(info.filename).suffix.lower()
            if ext not in SUPPORTED_FILE_TYPES:
                continue

            target = _safe_archive_member_path(extract_dir, info.filename)
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)

            mime, _ = mimetypes.guess_type(target)
            fh = open(target, "rb")  # noqa: SIM115
            opened_archive_files.append(fh)
            f = UploadFile(
                file=fh,
                filename=target.name,
                size=info.file_size,
                headers=Headers({"content-type": mime or "application/octet-stream"}),
            )
            all_files.append(f)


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
        return
    if len(data_bytes) > MAX_ARCHIVE_BYTES:
        raise HTTPException(status_code=400, detail="Archive file is too large")

    tmp_path = await save_temp_file(data_bytes, suffix=".zip", prefix="kb_")
    temp_paths.append(tmp_path)
    extract_dir = tempfile.mkdtemp(prefix="kb_")
    temp_dirs.append(extract_dir)
    try:
        _append_zip_uploads(
            zip_path=tmp_path,
            extract_dir=extract_dir,
            all_files=all_files,
            opened_archive_files=opened_archive_files,
        )
    except (OSError, zipfile.BadZipFile) as e:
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


async def _generate_and_persist_description(
    *,
    kb_id: str,
    saved_files: list[str],
    enable_llm_enrichment: bool,
    tenant_name: str | None = None,
    kb: Any | None = None,
) -> None:
    """Detached task: generate a KB description via LLM and patch the row.

    Scheduled via ``fire_and_forget``, which holds a strong reference (so
    the task can't be GC'd mid-flight) and drains on lifespan shutdown
    (so a SIGTERM during the LLM call doesn't silently abandon the row).
    Done-callback error logging is centralized there too — no local
    try/except needed.
    """
    generated = await generate_kb_description_if_missing(
        description="",
        enable_llm_enrichment=enable_llm_enrichment,
        saved_files=saved_files,
        tenant_id=tenant_name,
    )
    if not generated or not generated.strip():
        return

    # Keep the registry-cached KB instance in sync with the targeted DB
    # patch below; otherwise a later save on that object can write its stale
    # empty description back over the generated one.
    if kb is not None:
        kb.description = generated

    from framework.knowledge.kb_persistence import update_kb_description

    await update_kb_description(kb_id, generated)
    if tenant_name:
        from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache

        invalidate_tenant_prompt_block_cache(tenant_name)


@router.post("", status_code=201, response_model=KnowledgeBaseCreateResponse)
async def create_kb_from_files(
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
    # Chunking configuration
    chunk_size: int = Form(DEFAULT_CHUNK_SIZE),
    overlap_percentage: float = Form(0.15),
    chunking_strategy: str | None = Form(None),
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
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Create knowledge base from uploaded files.

    Supports:
    - Individual files (PDF, DOCX, TXT, MD, etc.)
    - Zip archives (automatically extracted)
    - Multiple file uploads

    Returns KB immediately with optional async enrichment queued in background.
    """
    opened_archive_files: list[Any] = []
    archive_temp_paths: list[str] = []
    archive_temp_dirs: list[str] = []

    try:
        # Validate configuration
        await validate_kb_config(
            name=name,
            description=description,
            chunk_size=chunk_size,
            overlap_percentage=overlap_percentage,
            vector_db_type=vector_db_type,
        )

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
                        continue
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
                except OSError:
                    try:
                        await archive.seek(0)
                        data_bytes = await archive.read()
                    except OSError:
                        try:
                            archive.file.seek(0)
                            data_bytes = archive.file.read()
                        except OSError:
                            data_bytes = b""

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

        # Save uploaded files
        saved_files = await save_uploaded_files(all_files, name)
        _close_files(opened_archive_files)
        _cleanup_archive_temps(archive_temp_paths, archive_temp_dirs)
        source_type = determine_source_type(saved_files)

        # Parse tags
        tags_list = [tag.strip() for tag in tags.split(",") if tag.strip()] if tags else []

        # Apply adaptive chunking defaults (optimizes chunk_size and strategy based on file types)
        chunk_size, overlap_percentage, chunking_strategy = apply_adaptive_chunking_defaults(
            source_type=source_type,
            file_paths=saved_files,
            chunk_size=chunk_size,
            overlap_percentage=overlap_percentage,
            chunking_strategy=chunking_strategy,
        )

        # Parse JSON fields
        kb_meta = parse_json_field(kb_metadata, "kb_metadata")
        parsed_enrichment_schema = (
            parse_json_field(enrichment_schema, "enrichment_schema") if enable_llm_enrichment else None
        )
        fields_list = parse_multi_vector_fields(multi_vector_fields)
        default_field_alphas_map = parse_field_alphas(default_field_alphas)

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
            created_by_user_id=current_user.auth0_user_id,
            tenant=current_user.tenant_name,
        )

        # Process and index KB (S3 upload + chunking + enrichment + embedding + vector storage)
        # Enrichment happens during chunking if enabled (cached, async)
        result = await process_and_index_kb(kb, saved_files, vector_db_type, current_user.tenant_name)

        # Register in runtime registry and assign to MainAgent
        await register_kb_in_registry(kb)
        await assign_kb_to_main_agent(kb.id)
        from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache

        invalidate_tenant_prompt_block_cache(current_user.tenant_name)

        # Auto-generate description in the background so the POST returns
        # immediately. The KB row already exists at this point — the task
        # just patches ``description`` once the LLM call returns.
        if not (description and description.strip()):
            from framework.utils.async_tasks import fire_and_forget

            fire_and_forget(
                _generate_and_persist_description(
                    kb_id=kb.id,
                    saved_files=saved_files,
                    enable_llm_enrichment=bool(enrichment_schema),
                    tenant_name=current_user.tenant_name,
                    kb=kb,
                ),
                description=f"kb-description-gen kb_id={kb.id}",
            )

        logger.info(f"Created KB '{name}' from {len(saved_files)} files")

        return {
            "message": f"Knowledge base '{name}' created successfully",
            "id": kb.id,
            "name": name,
            "files_uploaded": result["files_uploaded"],
            "status": result["status"],
            "configuration": kb.to_dict(),
            "source_type": source_type,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating KB '{name}' from files: {e}", exc_info=True)

        # Cleanup on error
        try:
            dir_path = Path("uploads/knowledge_bases") / name
            if dir_path.exists():
                import shutil

                shutil.rmtree(dir_path, ignore_errors=True)
        except OSError as cleanup_error:
            logger.warning(f"Failed to cleanup directory {dir_path}: {cleanup_error}")

        raise HTTPException(status_code=500, detail="Error creating knowledge base") from e
    finally:
        _close_files(opened_archive_files)
        _cleanup_archive_temps(archive_temp_paths, archive_temp_dirs)
