# pyright: reportArgumentType=false
import asyncio
from collections import OrderedDict
import contextlib
import hashlib
import json
import os as _os
from pathlib import Path
import tempfile
from typing import Any

from fastapi import Depends, File, Form, HTTPException, UploadFile  # type: ignore
from starlette.responses import StreamingResponse  # type: ignore

from app.endpoints.knowledge_bases import logger, router
from app.middleware.auth0_middleware import Auth0User, get_current_user
from framework.knowledge.chunking import ChunkingStrategy, get_document_type_config
from framework.knowledge.constants import DEFAULT_CHUNK_SIZE
from framework.llm.llm_protocol import LLMService
from framework.llm.response_formats import strict_json_schema
from framework.services import ServiceRegistry
from framework.utils.file_utils import SUPPORTED_FILE_TYPES, save_temp_file

# Process-local dedup for the preview LLM suggestion call. Uploads of the same
# files with the same chunking knobs produce the same prompt; cache the parsed
# response so back-to-back UI tweaks don't re-bill the model.
_PREVIEW_LLM_CACHE_MAX_ENTRIES = 64
_preview_llm_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
_preview_llm_cache_lock = asyncio.Lock()


def _preview_llm_cache_key(*, prompt: str, model: str, tenant_id: str | None) -> str:
    """Stable hash of inputs that determine the LLM suggestion output."""
    payload = json.dumps(
        {"prompt": prompt, "model": model, "tenant_id": tenant_id},
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# KB preview suggestions response — drives UX chips for metadata/multi-vector
# field recommendations. Strict schema so a missing/renamed field fails loudly
# rather than silently disabling a suggestion category.
_KB_PREVIEW_SCHEMA = strict_json_schema(
    "kb_preview_suggestions",
    properties={
        "recommended_metadata_fields": {"type": "array", "items": {"type": "string"}},
        "multi_vector_fields": {"type": "array", "items": {"type": "string"}},
        "enrichment_helpful": {"type": "boolean"},
        "kb_description": {"type": "string"},
        "metadata_suggestions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "key": {"type": "string"},
                    "value": {"type": "string"},
                    "confidence": {"type": "number"},
                },
                "required": ["key", "value", "confidence"],
                "additionalProperties": False,
            },
        },
    },
    required=[
        "recommended_metadata_fields",
        "multi_vector_fields",
        "enrichment_helpful",
        "kb_description",
        "metadata_suggestions",
    ],
)


def _strategy_from_str(name: str | None) -> ChunkingStrategy | None:
    if not name:
        return None
    name = str(name).lower().strip()
    mapping = {
        "recursive": ChunkingStrategy.RECURSIVE,
        "character": ChunkingStrategy.CHARACTER,
        "semantic": ChunkingStrategy.SEMANTIC,
        "markdown": ChunkingStrategy.MARKDOWN,
        "html": ChunkingStrategy.HTML,
        "code": ChunkingStrategy.CODE,
        "json": ChunkingStrategy.JSON,
        "token": ChunkingStrategy.TOKEN,
    }
    return mapping.get(name)


async def _materialize_uploads(files: list[UploadFile]) -> list[dict[str, str]]:
    """Write uploaded files (and zip contents) to temp files; return list of {path, original_name}."""
    paths: list[dict[str, str]] = []
    for f in files:
        try:
            filename = (f.filename or "").lower()
            if filename.endswith(".zip"):
                data = await f.read()
                if not data:
                    continue
                tmp_zip = await save_temp_file(data, suffix=".zip", prefix="kb_preview_")
                extract_dir = tempfile.mkdtemp(prefix="kb_preview_")
                import zipfile

                with zipfile.ZipFile(tmp_zip, "r") as zf:
                    zf.extractall(extract_dir)
                for root, _, filenames in _os.walk(extract_dir):
                    for fn in filenames:
                        full = _os.path.join(root, fn)

                        ext = Path(full).suffix.lower()
                        if ext not in SUPPORTED_FILE_TYPES:
                            continue
                        paths.append({"path": full, "original_name": Path(full).name})
            else:
                data = await f.read()
                if not data:
                    continue

                ext = Path(filename).suffix or ""
                tmp = await save_temp_file(data, suffix=ext or "", prefix="kb_preview_")
                # Preserve the original upload filename for display
                paths.append(
                    {
                        "path": tmp,
                        "original_name": getattr(f, "filename", Path(tmp).name),
                    }
                )
        except OSError as e:
            logger.warning(f"Failed to handle preview upload '{getattr(f, 'filename', 'unknown')}': {e}")
    return paths


def _source_type_from_ext(path: str) -> str:
    ext = Path(path).suffix.lower()
    if ext == ".pdf":
        return "pdf"
    elif ext in (".docx", ".doc"):
        return "docx"
    elif ext in (".pptx", ".ppt"):
        return "powerpoint"
    elif ext in (".xlsx", ".xls"):
        return "excel"
    return "file"


# Note: SSE streaming support plan (non-breaking):
# - Add optional query/body param `stream=true` to progressively send file previews via Server-Sent Events.
# - Keep current JSON behavior for `stream=false` (default). SSE will chunk per-file results as events.
# - Implementation sketch retained for future enablement; intentionally not wired to avoid breaking clients.


@router.post("/preview")
async def preview_knowledge_base(
    files: list[UploadFile] = File(...),
    chunk_size: int = Form(DEFAULT_CHUNK_SIZE),
    overlap_percentage: float = Form(0.15),
    chunking_strategy: str | None = Form(None),
    enable_llm_enrichment: bool = Form(False),
    kb_metadata: str | None = Form(None),
    # Optional preview controls kept in request body as Form fields
    max_files: int = Form(3),
    max_chunks_per_file: int = Form(5),
    # Optional streaming support: when true, progressively emit preview via SSE
    stream: bool = Form(False),
    # Optional: when true, return a flattened, table-friendly set of rows
    flatten: bool = Form(False),
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Preview chunking/enrichment on a small subset of uploaded files without persisting a KB.
    Returns sample chunks with metadata and lightweight suggestions.
    """
    try:
        if not files or len(files) == 0:
            raise HTTPException(status_code=400, detail="At least one file is required for preview")

        # Materialize uploads to temp paths
        paths = await _materialize_uploads(files)
        if not paths:
            raise HTTPException(status_code=400, detail="No valid files found in upload for preview")

        # Calculate chunk_overlap from percentage
        chunk_overlap = int(chunk_size * overlap_percentage)

        # Parse JSON inputs if provided
        default_metadata: dict[str, Any] | None = None
        try:
            if kb_metadata:
                default_metadata = json.loads(kb_metadata)
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Invalid metadata JSON: {e}") from e

        # Limit the number of files and chunks for preview (server-capped)
        MAX_FILES = max(1, min(5, int(max_files or 3)))
        MAX_CHUNKS_PER_FILE = max(1, min(20, int(max_chunks_per_file or 5)))
        preview_files = paths[:MAX_FILES]

        # Process each file individually using the appropriate source and config
        results: list[dict[str, Any]] = []
        metadata_keys = set()
        field_candidates = {"title", "section_title", "summary", "description"}  # defaults
        supported_strategies = [
            "recursive",
            "character",
            "semantic",
            "markdown",
            "html",
            "code",
            "json",
            "token",
        ]
        warnings: list[str] = []

        # Simple server-side guidance
        if chunk_overlap > chunk_size * 0.5:
            warnings.append("Chunk overlap is high (>50% of size); may cause redundancy.")
        if chunk_size > 4000:
            warnings.append("Chunk size is large; previews may be less responsive and retrieval less precise.")
        if chunk_size < 200 and chunking_strategy not in (None, "token"):
            warnings.append("Chunk size is very small; may fragment content excessively.")

        async def _process_file(file_item: dict[str, str]) -> dict[str, Any]:
            file_path = file_item.get("path")
            original_name = file_item.get("original_name")
            source_type = _source_type_from_ext(file_path)
            chunking_config = get_document_type_config(source_type)
            # Override size and overlap
            chunking_config.chunk_size = chunk_size
            chunking_config.overlap = chunk_overlap if chunk_overlap >= 1 else overlap_percentage
            # Optional strategy override
            cs = _strategy_from_str(chunking_strategy)
            if cs:
                with contextlib.suppress(Exception):
                    chunking_config.strategy = cs

            # Choose source class based on file type
            if source_type == "pdf":
                from framework.knowledge.sources.pdf import PdfKnowledgeSource

                src = PdfKnowledgeSource(
                    paths=[file_path],
                    chunking_config=chunking_config,
                    kb_metadata=default_metadata,
                )
            elif source_type == "docx":
                from framework.knowledge.sources.docx import DocxKnowledgeSource

                src = DocxKnowledgeSource(
                    paths=[file_path],
                    chunking_config=chunking_config,
                    kb_metadata=default_metadata,
                )
            elif source_type == "powerpoint":
                from framework.knowledge.sources.pptx import PowerPointKnowledgeSource

                src = PowerPointKnowledgeSource(
                    paths=[file_path],
                    chunking_config=chunking_config,
                    kb_metadata=default_metadata,
                )
            elif source_type == "excel":
                from framework.knowledge.sources.xlsx import ExcelKnowledgeSource

                src = ExcelKnowledgeSource(
                    paths=[file_path],
                    chunking_config=chunking_config,
                    kb_metadata=default_metadata,
                )
            else:
                from framework.knowledge.sources.file import FileKnowledgeSource

                src = FileKnowledgeSource(
                    paths=[file_path],
                    chunking_config=chunking_config,
                    kb_metadata=default_metadata,
                )

            # Load up to MAX_CHUNKS_PER_FILE chunks and collect metrics
            chunks: list[dict[str, Any]] = []
            per_file_token_total = 0
            per_file_word_total = 0
            per_file_char_total = 0
            per_file_estimated_total_chunks = None
            try:
                gen = src.load()
                count = 0
                async for doc in gen:  # type: ignore
                    # Collect metadata keys for suggestions
                    try:
                        if isinstance(doc.metadata, dict):
                            for k, v in doc.metadata.items():
                                metadata_keys.add(k)
                                if isinstance(v, (str, int, float)) and v not in (
                                    None,
                                    "",
                                ):
                                    field_candidates.add(k)
                    except (AttributeError, TypeError):
                        pass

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
                    if count >= MAX_CHUNKS_PER_FILE:
                        break
            except (RuntimeError, OSError) as e:
                logger.warning(f"Preview loading failed for {file_path}: {e}")

            return {
                "filename": Path(file_path).name,
                "original_name": original_name or Path(file_path).name,
                "source_type": source_type,
                "chunks": chunks,
                "metrics": {
                    "sampled_chunks": len(chunks),
                    "approx_word_count": per_file_word_total,
                    "approx_token_count": per_file_token_total,
                    "approx_character_count": per_file_char_total,
                    "estimated_total_chunks": per_file_estimated_total_chunks,
                },
            }

        if stream:
            import json as _json

            async def _sse_gen():
                total_chunks = 0
                try:
                    # Emit header event
                    header = {
                        "chunking": {
                            "chunk_size": chunk_size,
                            "overlap_percentage": overlap_percentage,
                            "chunking_strategy": chunking_strategy,
                        },
                        "supported_strategies": supported_strategies,
                        "warnings": warnings,
                    }
                    yield f"event: header\ndata: {_json.dumps(header)}\n\n"

                    for file_item in preview_files:
                        file_result = await _process_file(file_item)
                        total_chunks += len(file_result.get("chunks", []))
                        yield f"event: file\ndata: {_json.dumps(file_result)}\n\n"

                    # Build suggestions at the end (same logic as JSON path)
                    mv_fields = [
                        f for f in ["title", "section_title", "summary", "description"] if f in field_candidates
                    ]
                    if not mv_fields:
                        mv_fields = ["title", "summary"]
                    suggestions = {
                        "kb_metadata_keys": sorted(metadata_keys)[:20],
                        "multi_vector_fields": mv_fields,
                        "llm_enrichment_recommended": enable_llm_enrichment
                        or any(k in metadata_keys for k in ("keywords", "llm_summary")),
                    }
                    yield f"event: suggestions\ndata: {_json.dumps(suggestions)}\n\n"

                    # Done summary
                    done = {
                        "metrics": {
                            "total_files_sampled": len(preview_files),
                            "total_sampled_chunks": total_chunks,
                        }
                    }
                    yield f"event: done\ndata: {_json.dumps(done)}\n\n"
                except (RuntimeError, OSError) as e:
                    err = {"error": str(e)}
                    yield f"event: error\ndata: {_json.dumps(err)}\n\n"

            return StreamingResponse(
                _sse_gen(),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    # Allow immediate rendering in some proxies
                    "X-Accel-Buffering": "no",
                },
            )

        # Non-streaming JSON path
        for file_item in preview_files:
            file_result = await _process_file(file_item)
            results.append(file_result)

        mv_fields = [f for f in ["title", "section_title", "summary", "description"] if f in field_candidates]
        if not mv_fields:
            mv_fields = ["title", "summary"]

        suggestions = {
            "kb_metadata_keys": sorted(metadata_keys)[:20],
            "multi_vector_fields": mv_fields,
            "llm_enrichment_recommended": enable_llm_enrichment
            or any(k in metadata_keys for k in ("keywords", "llm_summary")),
            "kb_description": None,
            "metadata_suggestions": [],
        }

        # Use LLM service to refine suggestions (best‑effort; ignore errors)
        try:
            llm_service = ServiceRegistry.get("llm_service", LLMService)
            # Build a compact prompt from first few chunk previews
            preview_texts = []
            for f in results:
                for ch in f.get("chunks", [])[:2]:
                    t = ch.get("content_preview") or ""
                    if t:
                        preview_texts.append(t[:300])
                if len(preview_texts) >= 4:
                    break
            preview_blob = "\n---\n".join(preview_texts[:4])
            prompt = (
                "You are helping configure a retrieval knowledge base. "
                "Given sample chunk previews and discovered metadata keys, "
                "recommend: up to 3 metadata fields to standardize for "
                "filtering; up to 4 multi_vector_fields (title, section_title, "
                "summary, description, or any robust field present); whether "
                "LLM enrichment would be helpful; a short kb_description (≤2 "
                "sentences); and sample metadata_suggestions ({key, value, "
                "confidence 0-1}).\n\n"
                f"Metadata keys: {sorted(metadata_keys)[:20]}\n\n"
                f"Samples:\n{preview_blob}"
            )
            from config.settings import DEFAULT_ENRICHMENT_LLM_MODEL, DEFAULT_ENRICHMENT_LLM_TEMPERATURE

            cache_key = _preview_llm_cache_key(
                prompt=prompt,
                model=DEFAULT_ENRICHMENT_LLM_MODEL,
                tenant_id=current_user.tenant_name,
            )
            parsed: dict[str, Any] | None = None
            async with _preview_llm_cache_lock:
                cached = _preview_llm_cache.get(cache_key)
                if cached is not None:
                    _preview_llm_cache.move_to_end(cache_key)
                    parsed = cached

            if parsed is None:
                completion = await llm_service.create_chat_completion(
                    messages=[{"role": "user", "content": prompt}],
                    model=DEFAULT_ENRICHMENT_LLM_MODEL,
                    temperature=DEFAULT_ENRICHMENT_LLM_TEMPERATURE,
                    stream=False,
                    response_format=_KB_PREVIEW_SCHEMA,
                    tenant_id=current_user.tenant_name,
                    model_use_case="enrichment",
                )
                content = completion.choices[0].message.content if completion and completion.choices else None
                if content:
                    raw = json.loads(content)
                    if isinstance(raw, dict):
                        parsed = raw
                        async with _preview_llm_cache_lock:
                            _preview_llm_cache[cache_key] = parsed
                            _preview_llm_cache.move_to_end(cache_key)
                            while len(_preview_llm_cache) > _PREVIEW_LLM_CACHE_MAX_ENTRIES:
                                _preview_llm_cache.popitem(last=False)

            if parsed is not None:
                # Strict schema SHOULD enforce these shapes, but LiteLLM can
                # silently degrade `json_schema` → `json_object` on providers
                # that don't support structured output, so we still type-check
                # each field before slicing / assigning.
                recommended = parsed.get("recommended_metadata_fields")
                if isinstance(recommended, list):
                    suggestions["kb_metadata_keys"] = list(
                        {*suggestions["kb_metadata_keys"], *(str(x) for x in recommended[:10])}
                    )[:20]
                mv_fields = parsed.get("multi_vector_fields")
                if isinstance(mv_fields, list):
                    suggestions["multi_vector_fields"] = [str(x) for x in mv_fields[:4]]
                if isinstance(parsed.get("enrichment_helpful"), bool):
                    suggestions["llm_enrichment_recommended"] = parsed["enrichment_helpful"]
                if isinstance(parsed.get("kb_description"), str):
                    suggestions["kb_description"] = parsed["kb_description"] or None
                meta_sugs = parsed.get("metadata_suggestions")
                if isinstance(meta_sugs, list):
                    suggestions["metadata_suggestions"] = [item for item in meta_sugs[:10] if isinstance(item, dict)]
        except (
            json.JSONDecodeError,
            KeyError,
            AttributeError,
            TypeError,
            IndexError,
            ConnectionError,
            TimeoutError,
            ValueError,
        ) as exc:
            logger.debug(f"KB preview LLM suggestions failed (non-fatal): {exc}")

        if flatten:
            # Build table-friendly rows across all files/chunks
            rows: list[dict[str, Any]] = []
            for f in results:
                fname = f.get("filename")
                original_name = f.get("original_name")
                source_type = f.get("source_type")
                for ch in f.get("chunks", []):
                    md = ch.get("metadata") or {}
                    q = ch.get("quality") or {}
                    # Description priority: llm_summary -> metadata.description -> content_preview
                    desc = md.get("llm_summary") or md.get("description") or ch.get("content_preview")
                    row = {
                        "filename": fname,
                        "original_name": original_name,
                        "source_type": source_type,
                        "source_file": md.get("source_file") or fname,
                        "chunk_id": ch.get("id"),
                        "chunk_index": ch.get("chunk_index"),
                        "description": desc,
                        "token_count": (q.get("token_count") if isinstance(q, dict) else None),
                        "language": md.get("language"),
                        "keywords": md.get("keywords"),
                        "created_date": md.get("created_date"),
                        "modified_date": md.get("modified_date"),
                    }
                    rows.append(row)

            flat_preview = {
                "rows": rows,
                "columns": [
                    "filename",
                    "source_file",
                    "chunk_id",
                    "chunk_index",
                    "description",
                    "token_count",
                    "language",
                    "keywords",
                    "created_date",
                    "modified_date",
                ],
                "chunking": {
                    "chunk_size": chunk_size,
                    "chunk_overlap": chunk_overlap,
                    "chunking_strategy": chunking_strategy,
                },
                "metrics": {
                    "total_files_sampled": len(results),
                    "total_sampled_chunks": len(rows),
                },
                "supported_strategies": supported_strategies,
                "warnings": warnings,
            }

            return {
                "preview": flat_preview,
                "suggestions": suggestions,
            }

        return {
            "preview": {
                "files": results,
                "chunking": {
                    "chunk_size": chunk_size,
                    "chunk_overlap": chunk_overlap,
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
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error generating KB preview: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Error generating preview") from e
