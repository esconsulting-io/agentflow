from collections import defaultdict
from pathlib import Path as PathLib
from typing import Any
from urllib.parse import urlparse

from fastapi import Body, Depends, File, Form, HTTPException, Path, UploadFile  # type: ignore
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.helpers import get_authorized_kb_from_database
from app.endpoints.knowledge_bases.processors import (
    MAX_KB_CHUNK_SIZE,
    MAX_KB_CRAWL_DELAY_SECONDS,
    MAX_KB_CRAWL_DEPTH,
    MAX_KB_CRAWL_PAGES,
    MIN_KB_CHUNK_SIZE,
)
from app.endpoints.knowledge_bases.response_models import KnowledgeBaseUpdateResponse
from app.middleware.auth0_middleware import Auth0User, get_current_user
from framework.knowledge.sources.url_safety import UnsafeUrlError, assert_url_fetch_allowed
from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache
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


class UpdateKnowledgeBaseRequest(BaseModel):
    """Body for ``PUT /knowledge-bases/{id}``.

    Every field is optional. For scalar fields, a non-None value means
    "update this field" and ``null`` / omission both mean "leave
    unchanged" — same as the old ``request.get(...) is not None``
    pattern. For ``include_patterns`` / ``exclude_patterns``, the
    endpoint distinguishes "field was sent" (via
    ``model_fields_set``) from "field omitted" so ``null`` and ``[]``
    both clear the patterns, matching the old
    ``_coerce_pattern_list(None) -> []`` semantic. Bounds match the
    previous coerce helpers (``_coerce_int_at_least`` /
    ``_coerce_float_at_least``).
    """

    model_config = ConfigDict(extra="ignore")

    description: str | None = None
    tags: list[str] | None = None
    group: str | None = None
    icon: str | None = None
    icon_color: str | None = None
    animation_type: str | None = None
    chunk_size: int | None = Field(default=None, ge=MIN_KB_CHUNK_SIZE, le=MAX_KB_CHUNK_SIZE)
    overlap_percentage: float | None = Field(default=None, ge=0.0, lt=1.0, allow_inf_nan=False)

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

    @field_validator("include_patterns", "exclude_patterns", mode="after")
    @classmethod
    def _strip_pattern_list(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        return [item.strip() for item in value if isinstance(item, str) and item.strip()]


@router.put("/{id}", response_model=KnowledgeBaseUpdateResponse, response_model_exclude_none=True)
async def update_knowledge_base(
    body: UpdateKnowledgeBaseRequest = Body(...),
    id: str = Path(...),
    current_user: Auth0User = Depends(get_current_user),
):
    try:
        kb = await get_authorized_kb_from_database(id, current_user, write=True)

        # ``model_fields_set`` lets us distinguish "field was sent" from
        # "field defaulted to None", so callers can intentionally clear a
        # list-typed field by sending [].
        sent = body.model_fields_set
        updated_fields: list[str] = []

        if body.description is not None:
            kb.description = body.description
            updated_fields.append("description")
        if body.tags is not None:
            kb.tags = body.tags
            updated_fields.append("tags")
        if body.group is not None:
            kb.group = body.group
            updated_fields.append("group")
        if body.icon is not None:
            kb.icon = body.icon
            updated_fields.append("icon")
        if body.icon_color is not None:
            kb.icon_color = body.icon_color
            updated_fields.append("icon_color")
        if body.animation_type is not None:
            try:
                kb.animation_type = body.animation_type
                updated_fields.append("animation_type")
            except (TypeError, ValueError) as e:
                logger.warning(f"Invalid animation_type for KB '{id}': {e}")
        # Note: search_type, top_k, similarity_threshold are search-time parameters, not KB properties
        # They are passed to kb.search() method, not stored on the KB instance
        if body.chunk_size is not None:
            kb.chunk_size = body.chunk_size
            updated_fields.append("chunk_size")
        if body.overlap_percentage is not None:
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
            website_settings_changed = False

            if body.website_url is not None:
                try:
                    safe_url = await assert_url_fetch_allowed(body.website_url)
                except UnsafeUrlError as e:
                    raise HTTPException(status_code=400, detail=str(e)) from e
                # Re-saving an equivalent root URL (host case difference or a
                # root trailing slash) should not trigger a spurious recrawl.
                # Storage still uses safe_url unchanged.
                current_url = _canonical_website_url_for_compare(kb.source_paths[0]) if kb.source_paths else None
                same_url = current_url is not None and current_url == _canonical_website_url_for_compare(safe_url)
                website_settings_changed = kb.source_type != "website" or not same_url
                kb.source_type = "website"
                kb.source_paths = [safe_url]
                updated_fields.append("website_url")

            if body.max_crawl_depth is not None:
                website_settings_changed = (
                    website_settings_changed or website_config.get("max_crawl_depth") != body.max_crawl_depth
                )
                website_config["max_crawl_depth"] = body.max_crawl_depth
                updated_fields.append("max_crawl_depth")
            if body.max_crawl_pages is not None:
                website_settings_changed = (
                    website_settings_changed or website_config.get("max_crawl_pages") != body.max_crawl_pages
                )
                website_config["max_crawl_pages"] = body.max_crawl_pages
                updated_fields.append("max_crawl_pages")
            if body.crawl_delay is not None:
                website_settings_changed = (
                    website_settings_changed or website_config.get("crawl_delay") != body.crawl_delay
                )
                website_config["crawl_delay"] = body.crawl_delay
                updated_fields.append("crawl_delay")
            # Pattern lists clear when sent as ``null`` or ``[]`` — match the
            # old ``_coerce_pattern_list(None) -> []`` semantic. Use
            # ``model_fields_set`` so ``null`` is "send empty" and an
            # entirely missing key is "leave unchanged".
            if "include_patterns" in sent:
                value = body.include_patterns or []
                website_settings_changed = website_settings_changed or website_config.get("include_patterns") != value
                website_config["include_patterns"] = value
                updated_fields.append("include_patterns")
            if "exclude_patterns" in sent:
                value = body.exclude_patterns or []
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
            "id": kb.id,
            "name": kb.name,
            "description": kb.description,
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
        kb = await get_authorized_kb_from_database(id, current_user, write=True)

        new_paths: list[str] = []
        if files:
            from framework.utils.file_utils import save_uploaded_files

            saved = await save_uploaded_files(files, kb.name)
            new_paths.extend(saved)

        # Set updated_at BEFORE the lifecycle call so the internal
        # ``save_to_database`` inside add_content / replace_files /
        # remove_files persists this timestamp alongside source_paths.
        # Each of those methods already saves on real changes, so an
        # outer save here would be a redundant write.
        kb.updated_at = utc_now_naive()

        if action == "append":
            for path in new_paths:
                await kb.add_content(path=path, skip_if_exists=True)
        elif action == "replace":
            await kb.replace_files(new_paths)
        elif action == "remove":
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
            targets = await _resolve_remove_targets(kb, names)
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
        kb = await get_authorized_kb_from_database(id, current_user, write=True)

        action = str(request.get("action", "")).strip().lower()

        # Set updated_at BEFORE the lifecycle call so the internal
        # ``save_to_database`` inside add_content / replace_files /
        # remove_files persists this timestamp alongside source_paths.
        # Each of those methods already saves on real changes, so an
        # outer save here would be a redundant write.
        kb.updated_at = utc_now_naive()

        if action == "remove":
            names: list[str] = []
            raw = request.get("remove_filenames")
            if isinstance(raw, list):
                names = [str(n) for n in raw]
            elif isinstance(raw, str):
                parts = [s.strip() for s in raw.split(",") if s.strip()]
                names = parts if parts else [raw]

            targets = await _resolve_remove_targets(kb, names)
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
            kb_root = PathLib("uploads/knowledge_bases").resolve(strict=False)
            for p in paths_raw:
                sp = PathLib(str(p)).expanduser()
                sp = (PathLib.cwd() / sp).resolve(strict=False) if not sp.is_absolute() else sp.resolve(strict=False)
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
