import mimetypes
from pathlib import Path as PathLib
from typing import Any

from fastapi import File, Form, HTTPException, UploadFile  # type: ignore

from framework.knowledge.knowledge_base import KnowledgeBase
from framework.utils.file_utils import (
    SUPPORTED_FILE_TYPES,
    determine_source_type,
    save_uploaded_files,
    validate_uploaded_files,
)

from . import logger, router


@router.post("", status_code=201)
async def create_knowledge_base(
    files: list[UploadFile] = File(None),
    archive: UploadFile | None = File(None),
    archive_bytes: bytes | None = File(None),
    # NEW: Website crawling parameters
    website_url: str | None = Form(None),
    source_type: str = Form("file"),  # Allow explicit source type specification
    max_crawl_depth: int = Form(3),
    max_crawl_pages: int = Form(20),
    crawl_delay: float = Form(1.0),
    exclude_patterns: str | None = Form(None),
    include_patterns: str | None = Form(None),
    name: str = Form(...),
    description: str = Form(...),
    tags: str = Form(""),
    group: str = Form("Knowledge Bases"),
    icon: str | None = Form(None),
    icon_color: str | None = Form(None),
    animation_type: str | None = Form(None),
    search_type: str = Form("hybrid"),  # Updated based on RAG evaluation results
    top_k: int = Form(10),  # Increased for better recall
    similarity_threshold: float = Form(0.3),  # Lowered for better coverage
    chunk_size: int = Form(500),
    chunk_overlap: int = Form(50),
    chunking_strategy: str | None = Form(None),
    vector_db_type: str = Form("faiss"),
    user_metadata: str | None = Form(None),
    per_file_metadata: str | None = Form(None),
    enable_llm_enrichment: bool = Form(False),
    enable_multi_vector: bool = Form(False),
    multi_vector_fields: str | None = Form(None),
    default_title_alpha: float | None = Form(None),
    default_field_alphas: str | None = Form(None),
    enable_reranking: bool = Form(False),
    reranker_model: str | None = Form(None),
    # NEW: ML Processing Parameters
    enable_ml_processing: bool = Form(False),
    enable_layout_detection: bool = Form(True),
    enable_table_extraction: bool = Form(True),
    ml_confidence_threshold: float = Form(0.6),
):
    try:
        if KnowledgeBase.get(name):
            raise HTTPException(
                status_code=400, detail=f"Knowledge base '{name}' already exists"
            )

        all_files: list[UploadFile] = []
        if files:
            import os as _os
            import tempfile
            import zipfile

            from starlette.datastructures import UploadFile as StarletteUploadFile

            from framework.utils.file_utils import save_temp_file

            for file_obj in files:
                try:
                    if (file_obj.filename or "").lower().endswith(".zip"):
                        zip_bytes = await file_obj.read()
                        if not zip_bytes:
                            continue
                        tmp_zip = await save_temp_file(
                            zip_bytes, suffix=".zip", prefix=f"kb_{name}_"
                        )
                        extract_dir = tempfile.mkdtemp(prefix=f"kb_{name}_")
                        try:
                            with zipfile.ZipFile(tmp_zip, "r") as zf:
                                zf.extractall(extract_dir)
                            for root, _, filenames in _os.walk(extract_dir):
                                for fn in filenames:
                                    full = _os.path.join(root, fn)
                                    from pathlib import Path as _Path

                                    ext = _Path(full).suffix.lower()
                                    if ext not in SUPPORTED_FILE_TYPES:
                                        continue
                                    mime, _ = mimetypes.guess_type(full)
                                    f = StarletteUploadFile(
                                        filename=_Path(full).name, file=open(full, "rb")
                                    )
                                    try:
                                        f.content_type = (
                                            mime or "application/octet-stream"
                                        )
                                    except Exception:
                                        pass
                                    all_files.append(f)  # type: ignore
                        except Exception as e:
                            logger.warning(f"Failed to process zip in files: {e}")
                    else:
                        all_files.append(file_obj)
                except Exception as e:
                    logger.warning(
                        f"Error handling uploaded file '{getattr(file_obj, 'filename', 'unknown')}': {e}"
                    )

        if archive is not None or archive_bytes is not None:
            import os as _os
            import tempfile
            import zipfile

            from framework.utils.file_utils import save_temp_file

            data_bytes = b""
            if archive_bytes:
                data_bytes = archive_bytes
            elif archive is not None:
                try:
                    data_bytes = await archive.read()
                except Exception:
                    data_bytes = b""
                if not data_bytes:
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
                tmp_path = await save_temp_file(
                    data_bytes, suffix=".zip", prefix=f"kb_{name}_"
                )
                extract_dir = tempfile.mkdtemp(prefix=f"kb_{name}_")
                try:
                    with zipfile.ZipFile(tmp_path, "r") as zf:
                        zf.extractall(extract_dir)
                    from starlette.datastructures import (
                        UploadFile as StarletteUploadFile,
                    )

                    for root, _, filenames in _os.walk(extract_dir):
                        for fn in filenames:
                            full = _os.path.join(root, fn)
                            from pathlib import Path as _Path

                            ext = _Path(full).suffix.lower()
                            if ext not in SUPPORTED_FILE_TYPES:
                                continue
                            mime, _ = mimetypes.guess_type(full)
                            f = StarletteUploadFile(
                                filename=_Path(full).name, file=open(full, "rb")
                            )
                            try:
                                f.content_type = mime or "application/octet-stream"
                            except Exception:
                                pass
                            all_files.append(f)  # type: ignore
                except Exception as e:
                    logger.warning(f"Failed to process archive: {e}")

        # Handle different source types
        saved_files = []
        source_paths = []

        if website_url:
            # Website crawling mode
            import re

            if not re.match(r"^https?://", website_url):
                raise HTTPException(
                    status_code=400,
                    detail="Website URL must start with http:// or https://",
                )

            source_type = "website"
            source_paths = [website_url]

            # Parse exclude/include patterns
            exclude_list = None
            if exclude_patterns:
                try:
                    import json

                    exclude_list = json.loads(exclude_patterns)
                    if not isinstance(exclude_list, list):
                        raise ValueError("exclude_patterns must be a JSON array")
                except Exception as e:
                    raise HTTPException(
                        status_code=400, detail=f"Invalid exclude_patterns JSON: {e}"
                    )

            include_list = None
            if include_patterns:
                try:
                    import json

                    include_list = json.loads(include_patterns)
                    if not isinstance(include_list, list):
                        raise ValueError("include_patterns must be a JSON array")
                except Exception as e:
                    raise HTTPException(
                        status_code=400, detail=f"Invalid include_patterns JSON: {e}"
                    )

        elif all_files:
            # File upload mode
            await validate_uploaded_files(all_files)
            saved_files = await save_uploaded_files(all_files, name)
            source_paths = saved_files
            source_type = source_type or determine_source_type(saved_files)
        else:
            if archive is not None:
                raise HTTPException(
                    status_code=400, detail="Invalid or empty archive provided"
                )
            raise HTTPException(
                status_code=400,
                detail="No files provided. Upload files, provide an archive, or specify a website URL.",
            )

        tags_list = (
            [tag.strip() for tag in tags.split(",") if tag.strip()] if tags else []
        )

        # --- Adaptive defaults for chunking when client omitted explicit tuning ---
        try:
            # Only override if caller left defaults in place (aligns with UI heuristic behavior)
            if (
                chunking_strategy
                in (
                    None,
                    "",
                )
                and int(chunk_size or 0) == 500
                and int(chunk_overlap or 0) == 50
            ):
                import os as _os
                from pathlib import Path as _Path

                ext_counts: dict[str, int] = {}
                total_size = 0
                for p in saved_files:
                    try:
                        total_size += int(_os.path.getsize(p) or 0)
                    except Exception:
                        pass
                    try:
                        ext = _Path(p).suffix.lower().lstrip(".")
                        if ext:
                            ext_counts[ext] = ext_counts.get(ext, 0) + 1
                    except Exception:
                        pass

                predominant_ext = ""
                if ext_counts:
                    predominant_ext = max(ext_counts.items(), key=lambda kv: kv[1])[0]

                # Heuristic mapping (mirrors UI)
                rec_strategy = "recursive"
                rec_size = 1000
                rec_overlap = 200
                if predominant_ext in ("md",):
                    rec_strategy, rec_size, rec_overlap = "markdown", 800, 100
                elif predominant_ext in ("html", "htm"):
                    rec_strategy, rec_size, rec_overlap = "html", 1200, 150
                elif predominant_ext in ("json",):
                    rec_strategy, rec_size, rec_overlap = "json", 800, 50
                elif predominant_ext in ("csv",):
                    rec_strategy, rec_size, rec_overlap = "character", 600, 50
                elif predominant_ext in ("pdf", "doc", "docx", "rtf"):
                    rec_strategy, rec_size, rec_overlap = "recursive", 1400, 175
                else:
                    rec_strategy, rec_size, rec_overlap = "recursive", 1000, 200

                size_mb = total_size / (1024 * 1024) if total_size else 0
                if size_mb > 50:
                    # Larger corpora: increase size to reduce chunk count moderately
                    rec_size = min(2000, max(rec_size, 1500))
                    rec_overlap = max(150, rec_overlap)

                # Apply overrides
                chunking_strategy = rec_strategy
                chunk_size = int(rec_size)
                chunk_overlap = int(rec_overlap)
        except Exception:
            # Best-effort; fall back to provided defaults on any error
            pass

        default_metadata: dict[str, Any] | None = None
        per_file_meta: dict[str, dict[str, Any]] | None = None
        fields_list: list[str] | None = None
        try:
            if user_metadata:
                import json

                default_metadata = json.loads(user_metadata)
            if per_file_metadata:
                import json

                per_file_meta = json.loads(per_file_metadata)
            if multi_vector_fields:
                import json

                fields_list = json.loads(multi_vector_fields)
            # Parse optional per-field alpha weights
            default_field_alphas_map: dict[str, float] | None = None
            if default_field_alphas:
                import json

                parsed = json.loads(default_field_alphas)
                if isinstance(parsed, dict):
                    default_field_alphas_map = {}
                    for k, v in parsed.items():
                        try:
                            fv = float(v)
                            if fv < 0.0 or fv > 1.0:
                                raise ValueError()
                            default_field_alphas_map[str(k)] = fv
                        except Exception:
                            raise HTTPException(
                                status_code=400,
                                detail=f"default_field_alphas['{k}'] must be a number between 0 and 1",
                            )
                else:
                    raise HTTPException(
                        status_code=400,
                        detail="default_field_alphas must be a JSON object mapping field -> number",
                    )
        except Exception as e:
            raise HTTPException(
                status_code=400, detail=f"Invalid metadata or fields JSON: {e}"
            )

        # Strict type validation with clear messages
        if per_file_meta is not None:
            # Ensure values are objects
            for k, v in per_file_meta.items():
                if not isinstance(v, dict):
                    raise HTTPException(
                        status_code=400,
                        detail=f"per_file_metadata['{k}'] must be an object of key/value pairs",
                    )
        if fields_list is not None:
            if not isinstance(fields_list, list) or not all(
                isinstance(x, (str,)) for x in fields_list
            ):
                raise HTTPException(
                    status_code=400,
                    detail='multi_vector_fields must be a JSON array of strings (e.g., ["title","summary"])',
                )

        if (not description or not description.strip()) and enable_llm_enrichment:
            try:
                from framework.llm.llm_service import LLMService
                from framework.services import ServiceRegistry

                llm_service = ServiceRegistry.get("llm_service", LLMService)
                file_list_preview = "\n".join(
                    [f"- {PathLib(p).name}" for p in saved_files[:20]]
                )
                prompt = (
                    "You are summarizing a knowledge base composed of uploaded documents.\n"
                    "Write a concise 2-4 sentence description suitable for end-users.\n"
                    "Focus on what kinds of information the KB contains and typical use-cases.\n\n"
                    f"Files (sample):\n{file_list_preview}\n\n"
                    "Return only the description."
                )
                completion = await llm_service.create_chat_completion(
                    messages=[{"role": "user", "content": prompt}],
                    model="gpt-4o-mini",
                    temperature=0.2,
                    stream=False,
                )
                if completion and hasattr(completion, "choices") and completion.choices:
                    description = (completion.choices[0].message.content or "").strip()
            except Exception as e:
                logger.warning(f"Failed to auto-generate KB description: {e}")

        kb = KnowledgeBase(
            name=name,
            description=description,
            source_paths=source_paths,
            tags=tags_list,
            group=group,
            icon=icon or "circle-stack",
            icon_color=icon_color or "blue",
            icon_variant="outline",
            animation_type=animation_type or "none",
            source_type=source_type,
            search_type=search_type,
            top_k=top_k,
            similarity_threshold=similarity_threshold,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            chunking_strategy=chunking_strategy,
            vector_db_type=vector_db_type or "faiss",
            default_metadata=default_metadata,
            per_file_metadata=per_file_meta,
            enable_llm_enrichment=enable_llm_enrichment,
            enable_multi_vector=enable_multi_vector,
            multi_vector_fields=fields_list
            or ["title", "section_title", "summary", "description"],
            default_title_alpha=default_title_alpha,
            default_field_alphas=default_field_alphas_map or {},
            enable_reranking=enable_reranking,
            reranker_model=reranker_model or "sentence-transformers/all-MiniLM-L6-v2",
            # ML Processing Parameters
            enable_ml_processing=enable_ml_processing,
            enable_layout_detection=enable_layout_detection,
            enable_table_extraction=enable_table_extraction,
            ml_confidence_threshold=ml_confidence_threshold,
            # Website crawling parameters
            max_crawl_depth=max_crawl_depth,
            max_crawl_pages=max_crawl_pages,
            crawl_delay=crawl_delay,
            exclude_patterns=exclude_list,
            include_patterns=include_list,
        )

        await KnowledgeBase.register(kb, auto_initialize=True)
        try:
            from framework.knowledge.registry_persistence import save_kb_manifest_entry

            manifest_data = {
                "description": description,
                "group": group,
                "tags": tags_list,
                "vector_db_type": vector_db_type or "faiss",
                "search_type": search_type,
                "chunk_size": chunk_size,
                "chunk_overlap": chunk_overlap,
                "source_type": source_type,
            }

            if website_url:
                # For website crawling, store URL and crawling parameters
                manifest_data.update(
                    {
                        "website_url": website_url,
                        "max_crawl_depth": max_crawl_depth,
                        "max_crawl_pages": max_crawl_pages,
                        "crawl_delay": crawl_delay,
                        "exclude_patterns": exclude_list,
                        "include_patterns": include_list,
                    }
                )
            else:
                # For file uploads, store file list
                manifest_data["files"] = saved_files

            save_kb_manifest_entry(name, manifest_data)
        except Exception as _persist_err:
            logger.warning(
                f"Failed to persist KB manifest for '{name}': {_persist_err}"
            )
        if website_url:
            logger.info(f"Created knowledge base '{name}' from website: {website_url}")
            files_count = 0  # Will be determined during crawling
        else:
            logger.info(
                f"Created knowledge base '{name}' with {len(saved_files)} files"
            )
            files_count = len(saved_files)

        return {
            "message": f"Knowledge base '{name}' created successfully",
            "name": name,
            "files_uploaded": files_count,
            "status": "completed",
            "configuration": kb.to_dict(),
            "source_type": source_type,
            "website_url": website_url,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating knowledge base '{name}': {e}", exc_info=True)
        try:
            dir = PathLib("uploads/knowledge_bases") / name
            if dir.exists():
                import shutil

                shutil.rmtree(dir, ignore_errors=True)
        except (OSError, PermissionError) as cleanup_error:
            logger.warning(f"Failed to cleanup directory {dir}: {cleanup_error}")
        raise HTTPException(
            status_code=500, detail=f"Error creating knowledge base: {str(e)}"
        )
