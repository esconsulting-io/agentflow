"""
KB Creation from File Uploads

Focused endpoint for creating knowledge bases from uploaded files.
Supports individual files and zip archives.
"""

import contextlib
import mimetypes
import os as _os
import tempfile
import zipfile
from pathlib import Path

from fastapi import Depends, File, Form, HTTPException, UploadFile
from starlette.datastructures import UploadFile as StarletteUploadFile

from app.endpoints.knowledge_bases import logger, router
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from app.endpoints.knowledge_bases.processors import (
    apply_adaptive_chunking_defaults,
    create_kb_instance,
    generate_kb_description_if_missing,
    parse_field_alphas,
    parse_json_field,
    parse_multi_vector_fields,
    process_and_index_kb,
    register_kb_in_registry,
    save_kb_manifest,
    validate_kb_config,
)
from config.settings import DEFAULT_CHUNK_CONTEXT_MODEL
from framework.utils.file_utils import (
    SUPPORTED_FILE_TYPES,
    determine_source_type,
    save_uploaded_files,
    validate_uploaded_files,
)


async def _get_tenant_for_kb_creation() -> tuple[str, str | None]:
    """Get tenant_id and user_id for KB creation. Uses default tenant if not authenticated."""
    from framework.database.connection import get_database
    import sqlalchemy as sa
    
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text("SELECT id FROM tenants WHERE name = 'default' LIMIT 1")
        )
        row = result.fetchone()
        if not row:
            raise HTTPException(
                status_code=500,
                detail="Default tenant not found. Run migrations to create default tenant."
            )
        return str(row[0]), None

@router.post("/create-from-files", status_code=201)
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
    chunk_size: int = Form(1200),
    overlap_percentage: float = Form(0.15),
    chunking_strategy: str | None = Form(None),
    # Vector DB configuration
    vector_db_type: str = Form("pgvector"),
    # Advanced features
    enrichment_schema: str | None = Form(None),
    chunk_context_model: str | None = Form(DEFAULT_CHUNK_CONTEXT_MODEL),
    reranker_model: str | None = Form(None),
    multi_vector_fields: str | None = Form(None),
    kb_metadata: str | None = Form(None),
    # Multi-vector weights
    default_title_alpha: float | None = Form(None),
    default_field_alphas: str | None = Form(None),
):
    """
    Create knowledge base from uploaded files.
    
    Supports:
    - Individual files (PDF, DOCX, TXT, MD, etc.)
    - Zip archives (automatically extracted)
    - Multiple file uploads
    
    Returns KB immediately with optional async enrichment queued in background.
    """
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
            from framework.utils.file_utils import save_temp_file
            
            for file_obj in files:
                try:
                    # Handle zip files
                    if (file_obj.filename or "").lower().endswith(".zip"):
                        zip_bytes = await file_obj.read()
                        if not zip_bytes:
                            continue
                        
                        tmp_zip = await save_temp_file(zip_bytes, suffix=".zip", prefix=f"kb_{name}_")
                        extract_dir = tempfile.mkdtemp(prefix=f"kb_{name}_")
                        
                        try:
                            with zipfile.ZipFile(tmp_zip, "r") as zf:
                                zf.extractall(extract_dir)
                            
                            for root, _, filenames in _os.walk(extract_dir):
                                for fn in filenames:
                                    full = _os.path.join(root, fn)
                                    ext = Path(full).suffix.lower()
                                    
                                    if ext not in SUPPORTED_FILE_TYPES:
                                        continue
                                    
                                    mime, _ = mimetypes.guess_type(full)
                                    f = StarletteUploadFile(
                                        filename=Path(full).name,
                                        file=open(full, "rb")
                                    )
                                    with contextlib.suppress(Exception):
                                        f.content_type = mime or "application/octet-stream"
                                    all_files.append(f)
                        
                        except Exception as e:
                            logger.warning(f"Failed to process zip file: {e}")
                    
                    else:
                        all_files.append(file_obj)
                
                except Exception as e:
                    logger.warning(f"Error handling file '{getattr(file_obj, 'filename', 'unknown')}': {e}")
        
        # Handle archive parameter (alternative zip upload method)
        if archive is not None or archive_bytes is not None:
            from framework.utils.file_utils import save_temp_file
            
            data_bytes = b""
            if archive_bytes:
                data_bytes = archive_bytes
            elif archive is not None:
                try:
                    data_bytes = await archive.read()
                except Exception:
                    try:
                        await archive.seek(0)
                        data_bytes = await archive.read()
                    except Exception:
                        try:
                            archive.file.seek(0)
                            data_bytes = archive.file.read()
                        except Exception:
                            data_bytes = b""
            
            if data_bytes:
                tmp_path = await save_temp_file(data_bytes, suffix=".zip", prefix=f"kb_{name}_")
                extract_dir = tempfile.mkdtemp(prefix=f"kb_{name}_")
                
                try:
                    with zipfile.ZipFile(tmp_path, "r") as zf:
                        zf.extractall(extract_dir)
                    
                    for root, _, filenames in _os.walk(extract_dir):
                        for fn in filenames:
                            full = _os.path.join(root, fn)
                            ext = Path(full).suffix.lower()
                            
                            if ext not in SUPPORTED_FILE_TYPES:
                                continue
                            
                            mime, _ = mimetypes.guess_type(full)
                            f = StarletteUploadFile(
                                filename=Path(full).name,
                                file=open(full, "rb")
                            )
                            with contextlib.suppress(Exception):
                                f.content_type = mime or "application/octet-stream"
                            all_files.append(f)
                
                except Exception as e:
                    logger.warning(f"Failed to process archive: {e}")
        
        # Validate files
        if not all_files:
            raise HTTPException(
                status_code=400,
                detail="No files provided. Upload at least one file or archive."
            )
        
        await validate_uploaded_files(all_files)
        
        # Save uploaded files
        saved_files = await save_uploaded_files(all_files, name)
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
        parsed_enrichment_schema = parse_json_field(enrichment_schema, "enrichment_schema")
        fields_list = parse_multi_vector_fields(multi_vector_fields)
        default_field_alphas_map = parse_field_alphas(default_field_alphas)
        
        # Auto-generate description if missing
        description = await generate_kb_description_if_missing(
            description, bool(enrichment_schema), saved_files
        )
        
        # Get tenant for KB creation (uses default tenant for now)
        kb_tenant_id, kb_user_id = await _get_tenant_for_kb_creation()
        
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
            # Multi-tenancy (uses default tenant until full auth is implemented)
            tenant_id=kb_tenant_id,
            is_public=True,  # Default tenant KBs are public
            created_by_user_id=kb_user_id,
        )
        
        # Process and index KB (S3 upload + chunking + enrichment + embedding + vector storage)
        # Enrichment happens during chunking if enabled (cached, async)
        result = await process_and_index_kb(kb, saved_files, vector_db_type)
        
        # Register in runtime registry
        await register_kb_in_registry(kb)
        
        # Save manifest
        save_kb_manifest(kb, saved_files)
        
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
        except Exception as cleanup_error:
            logger.warning(f"Failed to cleanup directory {dir_path}: {cleanup_error}")
        
        raise HTTPException(
            status_code=500,
            detail=f"Error creating knowledge base: {str(e)}"
        )

