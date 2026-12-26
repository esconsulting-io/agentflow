# pyright: reportArgumentType=false
import asyncio
from collections import OrderedDict
from collections.abc import AsyncGenerator, AsyncIterator
import contextlib
from pathlib import Path
import shutil
import tempfile
from typing import Annotated, Any

from fastapi import Depends, File, Form, UploadFile

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.authorization import CALLER_OWNED, authorize
from agentflow_core.app.endpoints.knowledge_bases import logger, router
from agentflow_core.app.endpoints.knowledge_bases.processors import (
    MAX_KB_CRAWL_DELAY_SECONDS,
    MAX_KB_CRAWL_DEPTH,
    MAX_KB_CRAWL_PAGES,
    parse_kb_metadata_field,
    parse_url_patterns,
    resolve_overlap_percentage,
    validate_chunking_parameters,
    validate_website_crawl_config,
)
from agentflow_core.app.endpoints.knowledge_bases.response_models import (
    KnowledgeBasePreviewResponse,
    KnowledgeBaseWebsitePreviewResponse,
)
from agentflow_core.app.endpoints.knowledge_bases.settings_suggestions import suggest_kb_settings
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.app.sse_admission import acquire_sse_slot_or_503
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.knowledge.chunking import (
    ChunkingOverrides,
    get_supported_chunking_strategies,
    parse_chunking_strategy,
    resolve_chunking_config,
)
from agentflow_core.knowledge.kb_config import KB_VECTOR_FIELDS
from agentflow_core.knowledge.sources.file import FileKnowledgeSource
from agentflow_core.knowledge.sources.website import WebsiteIngestionError, WebsiteKnowledgeSource
from agentflow_core.knowledge.upload_staging import (
    ARCHIVE_ENTRY_INVALID_DETAIL,
    ARCHIVE_TOO_LARGE_DETAIL,
    SUPPORTED_FILE_TYPES,
    safe_extract_zip,
    save_temp_file,
)
from agentflow_core.knowledge.utils import get_document_type_from_extension
from agentflow_core.knowledge_errors import IndexingError, ZipExtractionError
from agentflow_core.security.redaction import exception_log_data, redact_text
from agentflow_core.security.url_safety import UnsafeUrlError, assert_url_fetch_allowed
from agentflow_core.streaming.response import create_sse_response
from agentflow_core.utils.async_tasks import await_cancellation_safe

_MAX_PREVIEW_CRAWL_DELAY_SECONDS = 1.0


class _PreviewEventStream(AsyncIterator[dict[str, Any]]):
    """Own materialized uploads even when SSE closes before consuming the first preview event."""

    def __init__(
        self, source: AsyncGenerator[dict[str, Any], None], temp_files: list[str], temp_dirs: list[str]
    ) -> None:
        self.source = source
        self.temp_files = temp_files
        self.temp_dirs = temp_dirs

    async def __anext__(self) -> dict[str, Any]:
        return await anext(self.source)

    async def aclose(self) -> None:
        try:
            await self.source.aclose()
        finally:
            _cleanup_preview_materialized(self.temp_files, self.temp_dirs)


def _parse_strategy_or_400(name: str | None):
    try:
        return parse_chunking_strategy(name)
    except ValueError as e:
        raise ApiError(400, ErrorCode.KNOWLEDGE_BASE_CREATE_INVALID, str(e)) from e


def _cleanup_preview_materialized(temp_files: list[str], temp_dirs: list[str]) -> None:
    for path in temp_files:
        with contextlib.suppress(OSError):
            Path(path).unlink()
    temp_files.clear()
    for directory in temp_dirs:
        with contextlib.suppress(OSError):
            shutil.rmtree(directory, ignore_errors=True)
    temp_dirs.clear()


async def _materialize_uploads(files: list[UploadFile]) -> tuple[list[dict[str, str]], list[str], list[str]]:
    """Write uploaded files and zip contents to temp paths; return paths plus cleanup handles."""
    paths: list[dict[str, str]] = []
    temp_files: list[str] = []
    temp_dirs: list[str] = []
    try:
        for f in files:
            try:
                filename = (f.filename or "").lower()
                if filename.endswith(".zip"):
                    data = await f.read()
                    if not data:
                        continue
                    tmp_zip = await save_temp_file(data, suffix=".zip", prefix="kb_preview_")
                    temp_files.append(tmp_zip)
                    extract_dir = tempfile.mkdtemp(prefix="kb_preview_")
                    temp_dirs.append(extract_dir)
                    try:
                        # A cancelled request waits for extraction to exit so cleanup cannot race its writes.
                        extracted = await await_cancellation_safe(
                            asyncio.to_thread(
                                safe_extract_zip, tmp_zip, extract_dir, allowed_extensions=SUPPORTED_FILE_TYPES
                            )
                        )
                        for full in extracted:
                            paths.append({"path": str(full), "original_name": full.name})
                    except ZipExtractionError as e:
                        logger.warning(
                            "Rejected preview archive",
                            event="kb.archive_rejected",
                            data={"reason": redact_text(e.detail)},
                        )
                        detail = ARCHIVE_TOO_LARGE_DETAIL if e.status_code == 413 else ARCHIVE_ENTRY_INVALID_DETAIL
                        raise ApiError(e.status_code, ErrorCode.KNOWLEDGE_BASE_UPLOAD_INVALID, detail) from e
                else:
                    data = await f.read()
                    if not data:
                        continue

                    ext = Path(filename).suffix or ""
                    tmp = await save_temp_file(data, suffix=ext or "", prefix="kb_preview_")
                    temp_files.append(tmp)
                    paths.append(
                        {
                            "path": tmp,
                            "original_name": getattr(f, "filename", Path(tmp).name),
                        }
                    )
            except OSError as e:
                logger.warning(
                    "Failed to handle preview upload",
                    event="kb_preview.upload.materialize_failed",
                    data={"filename": getattr(f, "filename", "unknown"), **exception_log_data(e)},
                )
        return paths, temp_files, temp_dirs
    except Exception:
        _cleanup_preview_materialized(temp_files, temp_dirs)
        raise


def _settings_excerpts(results: list[dict[str, Any]]) -> list[str]:
    return [
        text
        for result in results[:3]
        for chunk in result["chunks"][:3]
        if (text := chunk["content_preview"][:400].strip())
    ]


def _base_preview_suggestions(
    metadata_keys: set[str],
    *,
    enable_llm_enrichment: bool,
    include_extended_fields: bool = True,
) -> dict[str, Any]:
    suggestions = {
        "kb_metadata_keys": sorted(metadata_keys)[:20],
        # ``context`` is not offered: it is added for every KB with a contextual model.
        "multi_vector_fields": [field for field in KB_VECTOR_FIELDS if field != "context"],
        "llm_enrichment_recommended": enable_llm_enrichment
        or any(key in metadata_keys for key in ("keywords", "llm_summary")),
    }
    if include_extended_fields:
        suggestions["kb_description"] = None
        suggestions["metadata_suggestions"] = []
    return suggestions


@router.post(
    "/preview",
    response_model=KnowledgeBasePreviewResponse,
    dependencies=[authorize(CALLER_OWNED)],
    responses={
        200: {
            "content": {
                "text/event-stream": {
                    "schema": {"type": "string"},
                    "x-sse-data-schema": {"$ref": "#/components/schemas/KnowledgeBasePreviewEvent"},
                }
            }
        }
    },
)
async def preview_knowledge_base(
    files: list[UploadFile] = File(...),
    # ``chunk_size`` omitted/null = auto: each file's per-document-type YAML
    # default size applies — the same resolution ingestion uses.
    chunk_size: int | None = Form(None),
    overlap_percentage: float = Form(0.15),
    chunk_overlap: int | None = Form(None),
    chunking_strategy: str | None = Form(None),
    enable_llm_enrichment: bool = Form(False),
    kb_metadata: str | None = Form(None),
    # Optional preview controls kept in request body as Form fields
    max_files: int = Form(3),
    max_chunks_per_file: int = Form(5),
    # Optional streaming support: when true, progressively emit preview via SSE
    stream: bool = Form(False),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    suggest_settings: Annotated[bool, Form()] = False,
):
    """
    Preview chunking/enrichment on a small subset of uploaded files without persisting a KB.
    Returns sample chunks with metadata and lightweight suggestions. Set the multipart form field
    `stream=true` to receive header, file, suggestions, and done events as the preview progresses.
    A terminal error event reports a failure after the stream opens.
    """
    if suggest_settings and stream:
        raise ApiError(
            400, ErrorCode.KNOWLEDGE_BASE_CREATE_INVALID, "Settings suggestions require a non-streaming preview."
        )
    temp_files: list[str] = []
    temp_dirs: list[str] = []
    cleanup_deferred = False
    try:
        if not files or len(files) == 0:
            raise ApiError(
                400, ErrorCode.KNOWLEDGE_BASE_PREVIEW_FILES_REQUIRED, "At least one file is required for preview"
            )

        # Materialize uploads to temp paths
        paths, temp_files, temp_dirs = await _materialize_uploads(files)
        if not paths:
            raise ApiError(
                400, ErrorCode.KNOWLEDGE_BASE_PREVIEW_FILES_REQUIRED, "No valid files found in upload for preview"
            )

        overlap_percentage = resolve_overlap_percentage(
            chunk_size=chunk_size,
            overlap_percentage=overlap_percentage,
            chunk_overlap=chunk_overlap,
        )
        validate_chunking_parameters(
            chunk_size=chunk_size,
            overlap_percentage=overlap_percentage,
            chunking_strategy=chunking_strategy,
        )

        # Absolute overlap is only known up front for an explicit uniform size;
        # under auto sizing each file derives it from its resolved size.
        absolute_overlap = int(chunk_size * overlap_percentage) if chunk_size is not None else None

        # Parse JSON inputs if provided
        default_metadata = parse_kb_metadata_field(kb_metadata)

        # Limit the number of files and chunks for preview (server-capped)
        MAX_FILES = max(1, min(5, int(max_files or 3)))
        MAX_CHUNKS_PER_FILE = max(1, min(20, int(max_chunks_per_file or 5)))
        preview_files = paths[:MAX_FILES]

        # Process each file individually using the appropriate source and config
        results: list[dict[str, Any]] = []
        metadata_keys = set()
        supported_strategies = get_supported_chunking_strategies()
        strategy_override = _parse_strategy_or_400(chunking_strategy)
        warnings = _chunking_warnings(overlap_percentage, chunk_size, chunking_strategy)

        async def _process_file(file_item: dict[str, str]) -> dict[str, Any]:
            return await _preview_file(
                file_item=file_item,
                chunk_size=chunk_size,
                overlap_percentage=overlap_percentage,
                strategy_override=strategy_override,
                default_metadata=default_metadata,
                metadata_keys=metadata_keys,
                chunk_limit=MAX_CHUNKS_PER_FILE,
                warnings=warnings,
            )

        if stream:

            async def _sse_gen():
                total_chunks = 0
                try:
                    # Emit header event
                    header = {
                        "type": "header",
                        "chunking": {
                            "chunk_size": chunk_size,
                            "overlap_percentage": overlap_percentage,
                            "chunking_strategy": chunking_strategy,
                        },
                        "supported_strategies": supported_strategies,
                        "warnings": warnings,
                    }
                    yield header

                    for file_item in preview_files:
                        file_result = await _process_file(file_item)
                        total_chunks += len(file_result.get("chunks", []))
                        yield {"type": "file", **file_result}

                    suggestions = _base_preview_suggestions(
                        metadata_keys,
                        enable_llm_enrichment=enable_llm_enrichment,
                        include_extended_fields=False,
                    )
                    yield {"type": "suggestions", **suggestions}

                    # Done summary; warnings again in full so per-file load
                    # failures appended after the header event are not lost.
                    done = {
                        "type": "done",
                        "metrics": {
                            "total_files_sampled": len(preview_files),
                            "total_sampled_chunks": total_chunks,
                        },
                        "warnings": warnings,
                    }
                    yield done
                finally:
                    _cleanup_preview_materialized(temp_files, temp_dirs)

            lease = await acquire_sse_slot_or_503(tenant_id=current_user.tenant_name, user_id=current_user.user_id)
            response = create_sse_response(
                _PreviewEventStream(_sse_gen(), temp_files, temp_dirs),
                cancel_on_disconnect=False,
                sse_lease=lease,
                named_events=True,
            )
            cleanup_deferred = True
            return response

        # Non-streaming JSON path
        for file_item in preview_files:
            file_result = await _process_file(file_item)
            results.append(file_result)

        suggestions = _base_preview_suggestions(
            metadata_keys,
            enable_llm_enrichment=enable_llm_enrichment,
        )

        if suggest_settings:
            suggestions["settings"] = await suggest_kb_settings(_settings_excerpts(results), "files", current_user)
        return {
            "preview": {
                "files": results,
                "chunking": {
                    "chunk_size": chunk_size,
                    "chunk_overlap": absolute_overlap,
                    "chunking_strategy": chunking_strategy,
                },
                "metrics": {
                    "total_files_sampled": len(results),
                    "total_sampled_chunks": sum(len(f.get("chunks", [])) for f in results),
                },
                "supported_strategies": supported_strategies,
                "warnings": warnings,
            },
            "suggestions": suggestions,
        }
    finally:
        if not cleanup_deferred:
            _cleanup_preview_materialized(temp_files, temp_dirs)


def _chunking_warnings(overlap_percentage: float, chunk_size: int | None, chunking_strategy: str | None) -> list[str]:
    warnings: list[str] = []

    # Simple server-side guidance (size-relative checks need an explicit size)
    if overlap_percentage > 0.5:
        warnings.append("Chunk overlap is high (>50% of size); may cause redundancy.")
    if chunk_size is not None:
        if chunk_size > 4000:
            warnings.append("Chunk size is large; previews may be less responsive and retrieval less precise.")
        if chunk_size < 200 and chunking_strategy not in (None, "token"):
            warnings.append("Chunk size is very small; may fragment content excessively.")
    return warnings


async def _preview_file(
    *,
    file_item: dict[str, str],
    chunk_size: int | None,
    overlap_percentage: float,
    strategy_override,
    default_metadata,
    metadata_keys,
    chunk_limit: int,
    warnings: list[str],
) -> dict[str, Any]:
    file_path = file_item.get("path")
    original_name = file_item.get("original_name")
    document_type = get_document_type_from_extension(file_path)

    # Same per-file resolution as ingestion: extension-derived document
    # type, overlap fraction always applied, size/strategy only when set.
    src = FileKnowledgeSource(
        paths=[file_path],
        chunking_overrides=ChunkingOverrides(
            chunk_size=chunk_size,
            overlap=overlap_percentage,
            strategy=strategy_override,
        ),
        kb_metadata=default_metadata,
    )

    # Collect metrics for the bounded preview.
    chunks: list[dict[str, Any]] = []
    per_file_token_total = 0
    per_file_word_total = 0
    per_file_char_total = 0
    per_file_estimated_total_chunks = None
    load_error: str | None = None
    try:
        gen = src.load()
        count = 0
        async for doc in gen:
            if isinstance(doc.metadata, dict):
                metadata_keys.update(doc.metadata)

            qm = (doc.metadata or {}).get("chunk_quality") or {}
            token_count = qm.get("token_count") or (doc.metadata or {}).get("token_count") or 0
            character_count = qm.get("character_count") or (doc.metadata or {}).get("character_count") or 0
            word_count = qm.get("word_count") or 0
            per_file_token_total += int(token_count or 0)
            per_file_char_total += int(character_count or 0)
            per_file_word_total += int(word_count or 0)
            if per_file_estimated_total_chunks is None:
                try:
                    per_file_estimated_total_chunks = int((doc.metadata or {}).get("total_chunks"))
                except (ValueError, TypeError):
                    per_file_estimated_total_chunks = None

            chunks.append(
                {
                    "id": getattr(doc, "id", None),
                    "chunk_index": getattr(doc, "chunk_index", None),
                    "content_preview": (doc.content or "")[:400],
                    "metadata": doc.metadata,
                    "quality": {
                        "token_count": token_count,
                        "character_count": character_count,
                        "word_count": word_count,
                    },
                }
            )
            count += 1
            if count >= chunk_limit:
                break
    except (IndexingError, RuntimeError, OSError) as e:
        logger.warning(
            "Preview loading failed",
            event="kb_preview.file.load_failed",
            data={"file_path": str(file_path), **exception_log_data(e)},
        )
        load_error = redact_text(str(e))
        warnings.append(f"Failed to extract '{original_name or Path(file_path).name}': {load_error}")

    return {
        "filename": Path(file_path).name,
        "original_name": original_name or Path(file_path).name,
        "source_type": document_type,
        "error": load_error,
        "chunks": chunks,
        "metrics": {
            "sampled_chunks": len(chunks),
            "approx_word_count": per_file_word_total,
            "approx_token_count": per_file_token_total,
            "approx_character_count": per_file_char_total,
            "estimated_total_chunks": per_file_estimated_total_chunks,
        },
    }


@router.post(
    "/website-preview", response_model=KnowledgeBaseWebsitePreviewResponse, dependencies=[authorize(CALLER_OWNED)]
)
async def preview_website_knowledge_base(
    website_url: str = Form(...),
    # ``chunk_size`` omitted/null = auto: the website document type's YAML
    # default size applies — the same resolution ingestion uses.
    chunk_size: int | None = Form(None),
    overlap_percentage: float = Form(0.125),
    chunk_overlap: int | None = Form(None),
    chunking_strategy: str | None = Form("html"),
    enable_llm_enrichment: bool = Form(False),
    kb_metadata: str | None = Form(None),
    max_crawl_depth: int = Form(1),
    max_crawl_pages: int = Form(3),
    crawl_delay: float = Form(0.5),
    exclude_patterns: str | None = Form(None),
    include_patterns: str | None = Form(None),
    max_chunks_per_page: int = Form(5),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    suggest_settings: Annotated[bool, Form()] = False,
):
    """
    Preview website crawling and chunking without persisting a KB.

    This intentionally uses WebsiteKnowledgeSource so preview and creation share
    the same URL safety, redirect, same-origin, include, and exclude behavior.
    """
    if not website_url or not website_url.strip():
        raise ApiError(400, ErrorCode.KNOWLEDGE_BASE_URL_REQUIRED, "website_url is required for website preview")

    try:
        website_url = await assert_url_fetch_allowed(website_url)
    except UnsafeUrlError as e:
        raise ApiError(400, ErrorCode.KNOWLEDGE_BASE_URL_INVALID, str(e)) from e

    include_list = parse_url_patterns(include_patterns, "include_patterns")
    exclude_list = parse_url_patterns(exclude_patterns, "exclude_patterns")

    overlap_percentage = resolve_overlap_percentage(
        chunk_size=chunk_size,
        overlap_percentage=overlap_percentage,
        chunk_overlap=chunk_overlap,
    )
    validate_chunking_parameters(
        chunk_size=chunk_size,
        overlap_percentage=overlap_percentage,
        chunking_strategy=chunking_strategy,
    )
    strategy_override = _parse_strategy_or_400(chunking_strategy)

    default_metadata = parse_kb_metadata_field(kb_metadata)

    validate_website_crawl_config(
        min(max_crawl_depth, MAX_KB_CRAWL_DEPTH),
        min(max_crawl_pages, MAX_KB_CRAWL_PAGES),
        min(crawl_delay, MAX_KB_CRAWL_DELAY_SECONDS),
    )
    max_preview_depth = min(2, max_crawl_depth)
    max_preview_pages = min(5, int(max_crawl_pages))
    preview_crawl_delay = min(crawl_delay, _MAX_PREVIEW_CRAWL_DELAY_SECONDS)
    max_chunks_per_page = max(1, min(20, int(max_chunks_per_page or 5)))

    chunking_config = resolve_chunking_config(
        "website",
        ChunkingOverrides(
            chunk_size=chunk_size,
            overlap=overlap_percentage,
            strategy=strategy_override,
        ),
    )
    # Website preview resolves exactly one config, so the absolute overlap is
    # derived from the resolved size (YAML default under auto sizing).
    absolute_overlap = int(chunking_config.chunk_size * overlap_percentage)

    source = WebsiteKnowledgeSource(
        url=website_url,
        max_depth=max_preview_depth,
        max_pages=max_preview_pages,
        chunking_config=chunking_config,
        delay_between_requests=preview_crawl_delay,
        # Interactive previews clamp the whole effective delay — robots.txt
        # Crawl-delay included — to the preview pacing cap. Disallow rules
        # still apply unchanged; real crawls keep MAX_CRAWL_DELAY_SECONDS.
        max_robots_crawl_delay=_MAX_PREVIEW_CRAWL_DELAY_SECONDS,
        exclude_patterns=exclude_list,
        include_patterns=include_list,
        kb_metadata=default_metadata,
    )

    page_map, metadata_keys = await _collect_preview_pages(source, website_url, max_chunks_per_page)

    pages = list(page_map.values())
    suggestions = _base_preview_suggestions(metadata_keys, enable_llm_enrichment=enable_llm_enrichment)
    if suggest_settings:
        suggestions["settings"] = await suggest_kb_settings(_settings_excerpts(pages), "website", current_user)
    warnings: list[str] = []
    if crawl_delay > preview_crawl_delay:
        warnings.append("Preview crawl delay capped at 1 second per request.")
    if absolute_overlap > chunking_config.chunk_size * 0.5:
        warnings.append("Chunk overlap is high (>50% of size); may cause redundancy.")
    if source.crawl_errors:
        warnings.append(f"{len(source.crawl_errors)} page(s) could not be crawled.")

    return {
        "preview": {
            "files": pages,
            "chunking": {
                "chunk_size": chunking_config.chunk_size,
                "chunk_overlap": absolute_overlap,
                "chunking_strategy": chunking_config.strategy.value,
            },
            "metrics": {
                "total_files_sampled": len(pages),
                "total_sampled_chunks": sum(len(page.get("chunks", [])) for page in pages),
            },
            "supported_strategies": get_supported_chunking_strategies(),
            "warnings": warnings,
            "crawl_errors": [
                {
                    "url": str(error.get("url") or ""),
                    "status": error.get("status", "error"),
                    "error": "Page could not be crawled",
                }
                for error in source.crawl_errors[:10]
            ],
        },
        "suggestions": suggestions,
    }


async def _collect_preview_pages(source, website_url: str, max_chunks_per_page: int):
    page_map: OrderedDict[str, dict[str, Any]] = OrderedDict()
    metadata_keys: set[str] = set()

    try:
        async for doc in source.load():
            metadata = doc.metadata or {}
            page_url = str(metadata.get("url") or metadata.get("source_file") or website_url)
            if page_url not in page_map:
                page_map[page_url] = {
                    "filename": page_url,
                    "original_name": metadata.get("title") or page_url,
                    "source_type": "website",
                    "chunks": [],
                    "metrics": {
                        "sampled_chunks": 0,
                        "approx_word_count": 0,
                        "approx_token_count": 0,
                        "approx_character_count": 0,
                        "estimated_total_chunks": None,
                    },
                }

            page = page_map[page_url]
            chunks = page["chunks"]
            if len(chunks) >= max_chunks_per_page:
                continue

            metadata_keys.update(str(key) for key in metadata)

            quality = {
                "token_count": metadata.get("token_count") or 0,
                "character_count": metadata.get("character_count") or len(doc.content or ""),
                "word_count": len((doc.content or "").split()),
            }
            page["metrics"]["approx_token_count"] += int(quality["token_count"] or 0)
            page["metrics"]["approx_character_count"] += int(quality["character_count"] or 0)
            page["metrics"]["approx_word_count"] += int(quality["word_count"] or 0)
            if page["metrics"]["estimated_total_chunks"] is None:
                with contextlib.suppress(ValueError, TypeError):
                    page["metrics"]["estimated_total_chunks"] = int(metadata.get("total_chunks"))

            chunks.append(
                {
                    "id": getattr(doc, "id", None),
                    "chunk_index": getattr(doc, "chunk_index", None),
                    "content_preview": (doc.content or "")[:400],
                    "metadata": metadata,
                    "quality": quality,
                }
            )
            page["metrics"]["sampled_chunks"] = len(chunks)
    except WebsiteIngestionError as e:
        logger.warning(
            "Website preview crawl failed",
            event="kb.preview.website_crawl_failed",
            data={"error_type": type(e).__name__, "error": redact_text(str(e), max_chars=500)},
        )
        raise ApiError(
            502,
            ErrorCode.KNOWLEDGE_BASE_WEBSITE_CRAWL_FAILED,
            "The website could not be crawled. Its robots.txt may disallow crawling or be unreachable, "
            "or the site returned no readable HTML pages.",
        ) from e
    return page_map, metadata_keys
