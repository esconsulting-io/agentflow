from typing import Any

from fastapi import Body, File, Form, HTTPException, Path, UploadFile  # type: ignore

from framework.knowledge.knowledge_base import KnowledgeBase

from . import logger, router


@router.put("/{id}")
async def update_knowledge_base(request: dict[str, Any], id: str = Path(...)):
    try:
        kb = KnowledgeBase.get(id)
        if not kb:
            raise HTTPException(
                status_code=404, detail=f"Knowledge base '{id}' not found"
            )

        updated_fields: list[str] = []
        if (desc := request.get("description")) is not None:
            kb.description = desc
            updated_fields.append("description")
        if (tags := request.get("tags")) is not None:
            kb.tags = tags
            updated_fields.append("tags")
        if (group := request.get("group")) is not None:
            kb.group = group
            updated_fields.append("group")
        if (icon := request.get("icon")) is not None:
            kb.icon = icon
            updated_fields.append("icon")
        if (icon_color := request.get("icon_color")) is not None:
            kb.icon_color = icon_color
            updated_fields.append("icon_color")
        if (animation_type := request.get("animation_type")) is not None:
            try:
                kb.animation_type = animation_type
                updated_fields.append("animation_type")
            except Exception:
                pass
        if (st := request.get("search_type")) is not None:
            kb.search_type = kb._validate_search_type(st)
            updated_fields.append("search_type")
        if (tk := request.get("top_k")) is not None:
            kb.top_k = tk
            updated_fields.append("top_k")
        if (th := request.get("similarity_threshold")) is not None:
            kb.similarity_threshold = th
            updated_fields.append("similarity_threshold")
        if (cs := request.get("chunk_size")) is not None:
            try:
                kb.chunk_size = int(cs)
                updated_fields.append("chunk_size")
            except Exception:
                pass
        if (co := request.get("chunk_overlap")) is not None:
            try:
                kb.chunk_overlap = int(co)
                updated_fields.append("chunk_overlap")
            except Exception:
                pass

        from datetime import datetime, timezone

        kb.source_info["last_updated"] = datetime.now(timezone.utc).isoformat()
        try:
            from framework.knowledge.registry_persistence import save_kb_manifest_entry

            save_kb_manifest_entry(
                kb.name,
                {
                    "description": kb.description,
                    "group": kb.group,
                    "tags": kb.tags,
                    "vector_db_type": kb.vector_db_type,
                    "search_type": (
                        kb.search_type.value
                        if hasattr(kb.search_type, "value")
                        else kb.search_type
                    ),
                    "chunk_size": kb.chunk_size,
                    "chunk_overlap": kb.chunk_overlap,
                    "files": kb.source_paths,
                },
            )
        except Exception:
            pass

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
        raise HTTPException(
            status_code=500, detail=f"Error updating knowledge base: {str(e)}"
        )


@router.post("/{id}/update-files")
async def update_kb_files(
    id: str = Path(...),
    action: str = Form(...),  # append | replace | remove
    files: list[UploadFile] | None = File(None),
    remove_filenames: str | None = Form(None),  # JSON array of basenames
):
    try:
        kb = KnowledgeBase.get(id)
        if not kb:
            raise HTTPException(
                status_code=404, detail=f"Knowledge base '{id}' not found"
            )

        # Materialize uploads if provided
        new_paths: list[str] = []
        if files:
            from framework.utils.file_utils import save_uploaded_files

            saved = await save_uploaded_files(files, kb.name)
            new_paths.extend(saved)

        if action == "append":
            await kb.append_files(new_paths)
        elif action == "replace":
            await kb.replace_files(new_paths)
        elif action == "remove":
            targets: list[str] = []
            names: list[str] = []
            if remove_filenames:
                try:
                    import json

                    parsed = json.loads(remove_filenames)
                    if isinstance(parsed, list):
                        names = [str(n) for n in parsed]
                    elif isinstance(parsed, str):
                        names = [parsed]
                except Exception:
                    # Fallback: comma-separated
                    names = [
                        s.strip() for s in remove_filenames.split(",") if s.strip()
                    ]
            # Map basenames (with and without random prefix) to full paths in current kb
            from pathlib import Path as _Path

            def _strip_random_prefix(filename: str) -> str:
                # If filename starts with 8-hex chars + '_' then strip that prefix
                import re

                m = re.match(r"^[0-9a-fA-F]{8}_(.+)$", filename)
                return m.group(1) if m else filename

            existing = {}
            for p in kb.source_paths:
                fname = _Path(p).name
                existing[fname] = p
                existing[_strip_random_prefix(fname)] = p

            for n in names:
                key = n
                if key in existing:
                    targets.append(existing[key])
            if not targets:
                raise HTTPException(
                    status_code=400,
                    detail="No matching files to remove for provided basenames.",
                )
            await kb.remove_files(targets)
        else:
            raise HTTPException(
                status_code=400,
                detail="Invalid action. Use append, replace, or remove.",
            )

        from datetime import datetime, timezone

        kb.source_info["last_updated"] = datetime.now(timezone.utc).isoformat()
        try:
            from framework.knowledge.registry_persistence import save_kb_manifest_entry

            save_kb_manifest_entry(
                kb.name,
                {
                    "description": kb.description,
                    "group": kb.group,
                    "tags": kb.tags,
                    "vector_db_type": kb.vector_db_type,
                    "search_type": (
                        kb.search_type.value
                        if hasattr(kb.search_type, "value")
                        else kb.search_type
                    ),
                    "chunk_size": kb.chunk_size,
                    "chunk_overlap": kb.chunk_overlap,
                    "files": kb.source_paths,
                },
            )
        except Exception:
            pass
        stats = kb.get_stats()
        return {
            "message": f"KB '{kb.name}' {action} completed",
            "action": action,
            "files": len(kb.source_paths),
            "chunks": stats.get("total_chunks", 0),
            "status": "completed",
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating files for KB '{id}': {e}", exc_info=True)
        raise HTTPException(
            status_code=500, detail=f"Error updating KB files: {str(e)}"
        )


@router.post("/{id}/update-files-json")
async def update_kb_files_json(
    request: dict[str, Any] = Body(...),
    id: str = Path(...),
):
    """JSON body variant for file updates.

    Supported bodies:
    - Remove:
      { "action": "remove", "remove_filenames": ["file1.pdf", "file2.txt"] }
    - Append:
      { "action": "append", "file_paths": ["/abs/or/relative/path"] }
    - Replace:
      { "action": "replace", "file_paths": ["/abs/or/relative/path"] }
    """
    try:
        kb = KnowledgeBase.get(id)
        if not kb:
            raise HTTPException(
                status_code=404, detail=f"Knowledge base '{id}' not found"
            )

        action = str(request.get("action", "")).strip().lower()

        if action == "remove":
            names: list[str] = []
            raw = request.get("remove_filenames")
            if isinstance(raw, list):
                names = [str(n) for n in raw]
            elif isinstance(raw, str):
                parts = [s.strip() for s in raw.split(",") if s.strip()]
                names = parts if parts else [raw]

            from pathlib import Path as _Path

            # Support matching either the stored filename (with random prefix) or the original basename
            def _strip_random_prefix(filename: str) -> str:
                import re

                m = re.match(r"^[0-9a-fA-F]{8}_(.+)$", filename)
                return m.group(1) if m else filename

            existing = {}
            for p in kb.source_paths:
                fname = _Path(p).name
                existing[fname] = p
                existing[_strip_random_prefix(fname)] = p
            targets: list[str] = []
            for n in names:
                if n in existing:
                    targets.append(existing[n])
            if not targets:
                raise HTTPException(
                    status_code=400,
                    detail="No matching files to remove for provided basenames.",
                )
            await kb.remove_files(targets)

        elif action in ("append", "replace"):
            paths_raw = request.get("file_paths")
            if not isinstance(paths_raw, list) or not paths_raw:
                raise HTTPException(
                    status_code=400,
                    detail="file_paths must be a non-empty array for append/replace.",
                )

            # Sanitize and validate paths; allow only paths under uploads/knowledge_bases
            from pathlib import Path as _Path

            sanitized: list[str] = []
            kb_root = _Path("uploads/knowledge_bases").resolve(strict=False)
            for p in paths_raw:
                sp = _Path(str(p)).expanduser()
                if not sp.is_absolute():
                    sp = (_Path.cwd() / sp).resolve(strict=False)
                else:
                    sp = sp.resolve(strict=False)
                # Ensure the resolved path is within kb_root
                try:
                    # Python 3.11: use is_relative_to for clarity
                    if not sp.is_relative_to(kb_root):
                        raise HTTPException(
                            status_code=400, detail=f"Path not allowed: {sp}"
                        )
                except AttributeError:
                    # Fallback for older Python: manual check
                    if kb_root not in sp.parents and sp != kb_root:
                        raise HTTPException(
                            status_code=400, detail=f"Path not allowed: {sp}"
                        )
                sanitized.append(str(sp))

            if action == "append":
                await kb.append_files(sanitized)
            else:
                await kb.replace_files(sanitized)
        else:
            raise HTTPException(
                status_code=400,
                detail="Invalid action. Use append, replace, or remove.",
            )

        from datetime import datetime, timezone

        kb.source_info["last_updated"] = datetime.now(timezone.utc).isoformat()
        try:
            from framework.knowledge.registry_persistence import save_kb_manifest_entry

            save_kb_manifest_entry(
                kb.name,
                {
                    "description": kb.description,
                    "group": kb.group,
                    "tags": kb.tags,
                    "vector_db_type": kb.vector_db_type,
                    "search_type": (
                        kb.search_type.value
                        if hasattr(kb.search_type, "value")
                        else kb.search_type
                    ),
                    "chunk_size": kb.chunk_size,
                    "chunk_overlap": kb.chunk_overlap,
                    "files": kb.source_paths,
                },
            )
        except Exception:
            pass

        stats = kb.get_stats()
        return {
            "message": f"KB '{kb.name}' {action} completed",
            "action": action,
            "files": len(kb.source_paths),
            "chunks": stats.get("total_chunks", 0),
            "status": "completed",
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating files (JSON) for KB '{id}': {e}", exc_info=True)
        raise HTTPException(
            status_code=500, detail=f"Error updating KB files: {str(e)}"
        )
