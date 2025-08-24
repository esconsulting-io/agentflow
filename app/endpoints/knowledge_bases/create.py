from typing import Any, Dict, List, Optional
import mimetypes
from pathlib import Path as PathLib
from fastapi import HTTPException, UploadFile, File, Form  # type: ignore

from framework.knowledge.knowledge_base import KnowledgeBase
from framework.utils.file_utils import (
    get_file_metadata,
    validate_uploaded_files,
    save_uploaded_files,
    determine_source_type,
    cleanup_kb_data,
    SUPPORTED_FILE_TYPES,
)
from . import router, logger


@router.post("", status_code=201)
async def create_knowledge_base(
    files: List[UploadFile] = File(None),
    archive: Optional[UploadFile] = File(None),
    archive_bytes: Optional[bytes] = File(None),
    name: str = Form(...),
    description: str = Form(...),
    tags: str = Form(""),
    group: str = Form("Knowledge Bases"),
    icon: Optional[str] = Form(None),
    icon_color: Optional[str] = Form(None),
    animation_type: Optional[str] = Form(None),
    search_type: str = Form("semantic"),
    top_k: int = Form(5),
    similarity_threshold: float = Form(0.7),
    chunk_size: int = Form(500),
    chunk_overlap: int = Form(50),
    chunking_strategy: Optional[str] = Form(None),
    vector_db_type: str = Form("faiss"),
    user_metadata: Optional[str] = Form(None),
    per_file_metadata: Optional[str] = Form(None),
    enable_llm_enrichment: bool = Form(False),
    enable_multi_vector: bool = Form(False),
    multi_vector_fields: Optional[str] = Form(None),
    default_title_alpha: Optional[float] = Form(None),
    default_field_alphas: Optional[str] = Form(None),
):
    try:
        if KnowledgeBase.get(name):
            raise HTTPException(status_code=400, detail=f"Knowledge base '{name}' already exists")

        all_files: List[UploadFile] = []
        if files:
            from framework.utils.file_utils import save_temp_file
            import zipfile, tempfile, os as _os
            from starlette.datastructures import UploadFile as StarletteUploadFile
            for file_obj in files:
                try:
                    if (file_obj.filename or "").lower().endswith(".zip"):
                        zip_bytes = await file_obj.read()
                        if not zip_bytes:
                            continue
                        tmp_zip = await save_temp_file(zip_bytes, suffix=".zip", prefix=f"kb_{name}_")
                        extract_dir = tempfile.mkdtemp(prefix=f"kb_{name}_")
                        try:
                            with zipfile.ZipFile(tmp_zip, 'r') as zf:
                                zf.extractall(extract_dir)
                            for root, _, filenames in _os.walk(extract_dir):
                                for fn in filenames:
                                    full = _os.path.join(root, fn)
                                    from pathlib import Path as _Path
                                    ext = _Path(full).suffix.lower()
                                    if ext not in SUPPORTED_FILE_TYPES:
                                        continue
                                    mime, _ = mimetypes.guess_type(full)
                                    f = StarletteUploadFile(filename=_Path(full).name, file=open(full, 'rb'))
                                    try:
                                        f.content_type = mime or 'application/octet-stream'
                                    except Exception:
                                        pass
                                    all_files.append(f)  # type: ignore
                        except Exception as e:
                            logger.warning(f"Failed to process zip in files: {e}")
                    else:
                        all_files.append(file_obj)
                except Exception as e:
                    logger.warning(f"Error handling uploaded file '{getattr(file_obj, 'filename', 'unknown')}': {e}")

        if archive is not None or archive_bytes is not None:
            from framework.utils.file_utils import save_temp_file
            import zipfile, tempfile, os as _os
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
                tmp_path = await save_temp_file(data_bytes, suffix=".zip", prefix=f"kb_{name}_")
                extract_dir = tempfile.mkdtemp(prefix=f"kb_{name}_")
                try:
                    with zipfile.ZipFile(tmp_path, 'r') as zf:
                        zf.extractall(extract_dir)
                    from starlette.datastructures import UploadFile as StarletteUploadFile
                    for root, _, filenames in _os.walk(extract_dir):
                        for fn in filenames:
                            full = _os.path.join(root, fn)
                            from pathlib import Path as _Path
                            ext = _Path(full).suffix.lower()
                            if ext not in SUPPORTED_FILE_TYPES:
                                continue
                            mime, _ = mimetypes.guess_type(full)
                            f = StarletteUploadFile(filename=_Path(full).name, file=open(full, 'rb'))
                            try:
                                f.content_type = mime or 'application/octet-stream'
                            except Exception:
                                pass
                            all_files.append(f)  # type: ignore
                except Exception as e:
                    logger.warning(f"Failed to process archive: {e}")

        if not all_files:
            if archive is not None:
                raise HTTPException(status_code=400, detail="Invalid or empty archive provided")
            raise HTTPException(status_code=400, detail="No files provided. Upload files or an archive.")

        await validate_uploaded_files(all_files)
        saved_files = await save_uploaded_files(all_files, name)

        tags_list = [tag.strip() for tag in tags.split(",") if tag.strip()] if tags else []
        source_type = determine_source_type(saved_files)

        default_metadata: Optional[Dict[str, Any]] = None
        per_file_meta: Optional[Dict[str, Dict[str, Any]]] = None
        fields_list: Optional[List[str]] = None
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
            default_field_alphas_map: Optional[Dict[str, float]] = None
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
                            raise HTTPException(status_code=400, detail=f"default_field_alphas['{k}'] must be a number between 0 and 1")
                else:
                    raise HTTPException(status_code=400, detail="default_field_alphas must be a JSON object mapping field -> number")
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Invalid metadata or fields JSON: {e}")

        # Strict type validation with clear messages
        if default_metadata is not None and not isinstance(default_metadata, dict):
            raise HTTPException(status_code=400, detail="user_metadata must be a JSON object (e.g., {\"department\":\"sales\"})")
        if per_file_meta is not None:
            if not isinstance(per_file_meta, dict):
                raise HTTPException(status_code=400, detail="per_file_metadata must be a JSON object mapping filename -> object")
            # Ensure values are objects
            for k, v in per_file_meta.items():
                if not isinstance(v, dict):
                    raise HTTPException(status_code=400, detail=f"per_file_metadata['{k}'] must be an object of key/value pairs")
        if fields_list is not None:
            if not isinstance(fields_list, list) or not all(isinstance(x, (str,)) for x in fields_list):
                raise HTTPException(status_code=400, detail="multi_vector_fields must be a JSON array of strings (e.g., [\"title\",\"summary\"])" )

        if (not description or not description.strip()) and enable_llm_enrichment:
            try:
                from framework.services import ServiceRegistry
                from framework.llm.llm_service import LLMService
                llm_service = ServiceRegistry.get('llm_service', LLMService)
                file_list_preview = "\n".join([f"- {PathLib(p).name}" for p in saved_files[:20]])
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
                if completion and hasattr(completion, 'choices') and completion.choices:
                    description = (completion.choices[0].message.content or "").strip()
            except Exception as e:
                logger.warning(f"Failed to auto-generate KB description: {e}")

        kb = KnowledgeBase(
            name=name,
            description=description,
            source_paths=saved_files,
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
            multi_vector_fields=fields_list or ["title", "section_title", "summary", "description"],
            default_title_alpha=default_title_alpha,
            default_field_alphas=default_field_alphas_map or {},
        )

        await KnowledgeBase.register(kb, auto_initialize=True)
        logger.info(f"Created knowledge base '{name}' with {len(saved_files)} files")
        return {
            "message": f"Knowledge base '{name}' created successfully",
            "name": name,
            "files_uploaded": len(saved_files),
            "status": "completed",
            "configuration": kb.to_dict(),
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
        raise HTTPException(status_code=500, detail=f"Error creating knowledge base: {str(e)}")


