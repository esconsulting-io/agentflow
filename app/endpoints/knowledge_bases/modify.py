from typing import Any, Dict, List, Optional
import mimetypes
from pathlib import Path as PathLib
from fastapi import HTTPException, Path, UploadFile, File, Form  # type: ignore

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
    search_type: str = Form("semantic"),
    top_k: int = Form(5),
    similarity_threshold: float = Form(0.7),
    chunk_size: int = Form(500),
    chunk_overlap: int = Form(50),
    vector_db_type: str = Form("faiss"),
    user_metadata: Optional[str] = Form(None),
    per_file_metadata: Optional[str] = Form(None),
    enable_llm_enrichment: bool = Form(False),
    enable_multi_vector: bool = Form(False),
    multi_vector_fields: Optional[str] = Form(None),
    default_title_alpha: Optional[float] = Form(None),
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
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Invalid metadata or fields JSON: {e}")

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
            source_type=source_type,
            search_type=search_type,
            top_k=top_k,
            similarity_threshold=similarity_threshold,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            vector_db_type=vector_db_type or "faiss",
            default_metadata=default_metadata,
            per_file_metadata=per_file_meta,
            enable_llm_enrichment=enable_llm_enrichment,
            enable_multi_vector=enable_multi_vector,
            multi_vector_fields=fields_list or ["title", "section_title", "summary", "description"],
            default_title_alpha=default_title_alpha,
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


@router.put("/{id}")
async def update_knowledge_base(request: Dict[str, Any], id: str = Path(...)):
    try:
        kb = KnowledgeBase.get(id)
        if not kb:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{id}' not found")

        updated_fields: List[str] = []
        if (desc := request.get("description")) is not None:
            kb.description = desc
            updated_fields.append("description")
        if (tags := request.get("tags")) is not None:
            kb.tags = tags
            updated_fields.append("tags")
        if (group := request.get("group")) is not None:
            kb.group = group
            updated_fields.append("group")
        if (st := request.get("search_type")) is not None:
            kb.search_type = kb._validate_search_type(st)
            updated_fields.append("search_type")
        if (tk := request.get("top_k")) is not None:
            kb.top_k = tk
            updated_fields.append("top_k")
        if (th := request.get("similarity_threshold")) is not None:
            kb.similarity_threshold = th
            updated_fields.append("similarity_threshold")

        from datetime import datetime, timezone
        kb.source_info["last_updated"] = datetime.now(timezone.utc).isoformat()

        result = {
            "message": f"Knowledge base '{id}' updated successfully",
            "name": kb.name,
            "updated_fields": updated_fields,
            "configuration": kb.to_dict(),
        }
        logger.info(f"Updated knowledge base '{id}': {', '.join(updated_fields)}")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating knowledge base '{id}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error updating knowledge base: {str(e)}")


@router.delete("/{id}")
async def delete_knowledge_base(id: str = Path(...)):
    try:
        kb = KnowledgeBase.get(id)
        if not kb:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{id}' not found")

        if kb.id in KnowledgeBase._knowledge_bases:
            del KnowledgeBase._knowledge_bases[kb.id]
        if kb.name in KnowledgeBase._name_to_id:
            del KnowledgeBase._name_to_id[kb.name]

        await cleanup_kb_data(kb.name)
        logger.info(f"Deleted knowledge base '{id}'")
        return {"message": f"Knowledge base '{id}' deleted successfully"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting knowledge base '{id}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error deleting knowledge base: {str(e)}")


@router.post("/{id}/refresh")
async def refresh_knowledge_base(id: str = Path(...)):
    try:
        kb = KnowledgeBase.get(id)
        if not kb:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{id}' not found")

        await kb.build_or_load()
        from datetime import datetime, timezone
        kb.source_info["last_updated"] = datetime.now(timezone.utc).isoformat()
        stats = kb.get_stats()
        result = {
            "message": f"Knowledge base '{id}' refresh completed",
            "name": kb.name,
            "files_processed": len(kb.source_paths),
            "chunks_updated": stats.get("total_chunks", 0),
            "status": "completed",
        }
        logger.info(f"Refreshed knowledge base '{id}'")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error refreshing knowledge base '{id}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error refreshing knowledge base: {str(e)}")


