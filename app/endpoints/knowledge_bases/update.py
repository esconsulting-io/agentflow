import math
from typing import Any

from fastapi import Body, Depends, File, Form, HTTPException, Path, UploadFile  # type: ignore
from yarl import URL

from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.helpers import get_kb_from_database
from framework.knowledge.sources.url_safety import UnsafeUrlError, assert_url_fetch_allowed
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache
from framework.utils.datetime_utils import utc_now_naive


def _coerce_pattern_list(value: Any, field_name: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    raise HTTPException(status_code=400, detail=f"{field_name} must be a list of strings")


def _coerce_int_at_least(value: Any, field_name: str, minimum: int) -> int:
    if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
        raise HTTPException(status_code=400, detail=f"{field_name} must be an integer")
    try:
        coerced = int(value)
    except (TypeError, ValueError) as e:
        raise HTTPException(status_code=400, detail=f"{field_name} must be an integer") from e
    if coerced < minimum:
        raise HTTPException(status_code=400, detail=f"{field_name} must be at least {minimum}")
    return coerced


def _coerce_float_at_least(value: Any, field_name: str, minimum: float) -> float:
    try:
        coerced = float(value)
    except (TypeError, ValueError) as e:
        raise HTTPException(status_code=400, detail=f"{field_name} must be a number") from e
    if not math.isfinite(coerced):
        raise HTTPException(status_code=400, detail=f"{field_name} must be a finite number")
    if coerced < minimum:
        raise HTTPException(status_code=400, detail=f"{field_name} must be at least {minimum:g}")
    return coerced


@router.put("/{id}")
async def update_knowledge_base(
    request: dict[str, Any],
    id: str = Path(...),
    current_user: Auth0User = Depends(get_current_user),
):
    try:
        kb = await get_kb_from_database(id)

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
            except (TypeError, ValueError) as e:
                logger.warning(f"Invalid animation_type for KB '{id}': {e}")
        # Note: search_type, top_k, similarity_threshold are search-time parameters, not KB properties
        # They are passed to kb.search() method, not stored on the KB instance
        if (cs := request.get("chunk_size")) is not None:
            try:
                kb.chunk_size = int(cs)
                updated_fields.append("chunk_size")
            except (TypeError, ValueError) as e:
                logger.warning(f"Invalid chunk_size for KB '{id}': {e}")
        if (op := request.get("overlap_percentage")) is not None:
            try:
                kb.overlap_percentage = float(op)
                updated_fields.append("overlap_percentage")
            except (TypeError, ValueError) as e:
                logger.warning(f"Invalid overlap_percentage for KB '{id}': {e}")

        website_fields = {
            "website_url",
            "max_crawl_depth",
            "max_crawl_pages",
            "crawl_delay",
            "include_patterns",
            "exclude_patterns",
        }
        if website_fields.intersection(request):
            website_config = dict((kb.source_config or {}).get("website") or {})
            website_settings_changed = False

            if "website_url" in request:
                raw_url = str(request.get("website_url") or "").strip()
                if not raw_url:
                    raise HTTPException(status_code=400, detail="website_url cannot be empty")
                try:
                    safe_url = await assert_url_fetch_allowed(raw_url)
                except UnsafeUrlError as e:
                    raise HTTPException(status_code=400, detail=str(e)) from e
                # Compare via yarl so re-saving an equivalent URL (host case
                # difference, root trailing slash) doesn't trigger a spurious
                # recrawl. Storage still uses safe_url unchanged.
                same_url = bool(kb.source_paths) and URL(kb.source_paths[0]) == URL(safe_url)
                website_settings_changed = kb.source_type != "website" or not same_url
                kb.source_type = "website"
                kb.source_paths = [safe_url]
                updated_fields.append("website_url")

            if "max_crawl_depth" in request:
                value = _coerce_int_at_least(request["max_crawl_depth"], "max_crawl_depth", 0)
                website_settings_changed = website_settings_changed or website_config.get("max_crawl_depth") != value
                website_config["max_crawl_depth"] = value
                updated_fields.append("max_crawl_depth")
            if "max_crawl_pages" in request:
                value = _coerce_int_at_least(request["max_crawl_pages"], "max_crawl_pages", 1)
                website_settings_changed = website_settings_changed or website_config.get("max_crawl_pages") != value
                website_config["max_crawl_pages"] = value
                updated_fields.append("max_crawl_pages")
            if "crawl_delay" in request:
                value = _coerce_float_at_least(request["crawl_delay"], "crawl_delay", 0)
                website_settings_changed = website_settings_changed or website_config.get("crawl_delay") != value
                website_config["crawl_delay"] = value
                updated_fields.append("crawl_delay")
            if "include_patterns" in request:
                value = _coerce_pattern_list(request.get("include_patterns"), "include_patterns")
                website_settings_changed = website_settings_changed or website_config.get("include_patterns") != value
                website_config["include_patterns"] = value
                updated_fields.append("include_patterns")
            if "exclude_patterns" in request:
                value = _coerce_pattern_list(request.get("exclude_patterns"), "exclude_patterns")
                website_settings_changed = website_settings_changed or website_config.get("exclude_patterns") != value
                website_config["exclude_patterns"] = value
                updated_fields.append("exclude_patterns")

            if website_settings_changed:
                website_config["needs_refresh"] = True

            kb.source_config = {**(kb.source_config or {}), "website": website_config}

        kb.updated_at = utc_now_naive()
        if not getattr(kb, "_tenant", None):
            kb._tenant = current_user.tenant_name

        # Save changes to database (critical - this was missing!)
        if updated_fields:
            await kb.save_to_database()
            # Catalog-visible fields (description, icon, ...) may have changed,
            # so the rendered `<available_knowledge_bases>` block is stale.
            invalidate_tenant_prompt_block_cache(current_user.tenant_name)
            logger.info(f"Saved KB '{id}' updates to database: {', '.join(updated_fields)}")

        # No manifest persistence (database is the source of truth)

        result = {
            "message": f"Knowledge base '{id}' updated successfully",
            "name": kb.name,
            "updated_fields": updated_fields,
            "configuration": kb.to_dict(),
        }
        if getattr(kb, "source_type", None) == "website":
            result["requires_refresh"] = bool(((kb.source_config or {}).get("website") or {}).get("needs_refresh"))
        logger.info(f"Updated knowledge base '{id}': {', '.join(updated_fields)}")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating knowledge base '{id}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Error updating knowledge base") from e


@router.post("/{id}/update-files")
async def update_kb_files(
    id: str = Path(...),
    action: str = Form(...),  # append | replace | remove
    files: list[UploadFile] | None = File(None),
    remove_filenames: str | None = Form(None),  # JSON array of basenames
    current_user: Auth0User = Depends(get_current_user),
):
    try:
        kb = await get_kb_from_database(id)

        new_paths: list[str] = []
        if files:
            from framework.utils.file_utils import save_uploaded_files

            saved = await save_uploaded_files(files, kb.name)
            new_paths.extend(saved)

        if action == "append":
            for path in new_paths:
                await kb.add_content(path=path, skip_if_exists=True)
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
                except (json.JSONDecodeError, KeyError):
                    # Fallback: comma-separated
                    names = [s.strip() for s in remove_filenames.split(",") if s.strip()]
            # Map basenames (with and without random prefix) to full paths in current kb

            def _strip_random_prefix(filename: str) -> str:
                # If filename starts with 8-hex chars + '_' then strip that prefix
                import re

                m = re.match(r"^[0-9a-fA-F]{8}_(.+)$", filename)
                return m.group(1) if m else filename

            existing = {}
            for p in kb.source_paths:
                fname = Path(p).name
                existing[fname] = p
                existing[_strip_random_prefix(fname)] = p

            for n in names:
                if n in existing:
                    targets.append(existing[n])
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

        kb.updated_at = utc_now_naive()
        # No manifest persistence (database is the source of truth)
        stats = await kb.get_stats()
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
        raise HTTPException(status_code=500, detail="Error updating KB files") from e


@router.post("/{id}/update-files-json")
async def update_kb_files_json(
    request: dict[str, Any] = Body(...),
    id: str = Path(...),
    current_user: Auth0User = Depends(get_current_user),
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
        kb = await get_kb_from_database(id)

        action = str(request.get("action", "")).strip().lower()

        if action == "remove":
            names: list[str] = []
            raw = request.get("remove_filenames")
            if isinstance(raw, list):
                names = [str(n) for n in raw]
            elif isinstance(raw, str):
                parts = [s.strip() for s in raw.split(",") if s.strip()]
                names = parts if parts else [raw]

            # Support matching either the stored filename (with random prefix) or the original basename
            def _strip_random_prefix(filename: str) -> str:
                import re

                m = re.match(r"^[0-9a-fA-F]{8}_(.+)$", filename)
                return m.group(1) if m else filename

            existing = {}
            for p in kb.source_paths:
                fname = Path(p).name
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

            sanitized: list[str] = []
            kb_root = Path("uploads/knowledge_bases").resolve(strict=False)
            for p in paths_raw:
                sp = Path(str(p)).expanduser()
                sp = (Path.cwd() / sp).resolve(strict=False) if not sp.is_absolute() else sp.resolve(strict=False)
                # Ensure the resolved path is within kb_root
                try:
                    # Python 3.11: use is_relative_to for clarity
                    if not sp.is_relative_to(kb_root):
                        raise HTTPException(status_code=400, detail=f"Path not allowed: {sp}")
                except AttributeError:  # Fallback for older Python: manual check
                    if kb_root not in sp.parents and sp != kb_root:
                        raise HTTPException(status_code=400, detail=f"Path not allowed: {sp}") from None
                sanitized.append(str(sp))

            if action == "append":
                for path in sanitized:
                    await kb.add_content(path=path, skip_if_exists=True)
            else:
                await kb.replace_files(sanitized)
        else:
            raise HTTPException(
                status_code=400,
                detail="Invalid action. Use append, replace, or remove.",
            )

        kb.updated_at = utc_now_naive()

        # Save changes to database (critical - this was missing!)
        await kb.save_to_database()
        logger.info(f"Saved KB '{id}' file updates to database")
        # No manifest persistence (database is the source of truth)

        stats = await kb.get_stats()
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
        raise HTTPException(status_code=500, detail="Error updating KB files") from e
