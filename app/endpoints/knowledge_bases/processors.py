"""
Shared KB Processing Logic

Common functions used by both file and URL KB creation endpoints.
Reduces code duplication and centralizes business logic.
"""

import contextlib
import json
import math
from pathlib import Path
import re
from typing import Any

from fastapi import HTTPException

from app.endpoints.knowledge_bases import logger
from framework.knowledge import kb_registry
from framework.knowledge.constants import DEFAULT_CHUNK_SIZE, MAX_CONFIGURABLE_CHUNK_SIZE, MIN_CONFIGURABLE_CHUNK_SIZE
from framework.knowledge.icon_contract import validate_kb_icon
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.services import ServiceRegistry
from framework.services.s3_service import get_s3_service

_UNSAFE_KB_NAME_RE = re.compile(r"[/\\\x00-\x1f]")
MIN_KB_CHUNK_SIZE = MIN_CONFIGURABLE_CHUNK_SIZE
MAX_KB_CHUNK_SIZE = MAX_CONFIGURABLE_CHUNK_SIZE
MIN_KB_CRAWL_DEPTH = 0
MAX_KB_CRAWL_DEPTH = 10
MAX_KB_CRAWL_PAGES = 100
MIN_KB_CRAWL_DELAY_SECONDS = 0.0
MAX_KB_CRAWL_DELAY_SECONDS = 10.0


def validate_website_crawl_config(max_crawl_depth: int, max_crawl_pages: int, crawl_delay: float) -> None:
    """Validate website crawling controls shared by create and preview endpoints."""
    if max_crawl_depth < MIN_KB_CRAWL_DEPTH or max_crawl_depth > MAX_KB_CRAWL_DEPTH:
        raise HTTPException(
            status_code=400, detail=f"max_crawl_depth must be between {MIN_KB_CRAWL_DEPTH} and {MAX_KB_CRAWL_DEPTH}"
        )
    if max_crawl_pages < 1 or max_crawl_pages > MAX_KB_CRAWL_PAGES:
        raise HTTPException(status_code=400, detail=f"max_crawl_pages must be between 1 and {MAX_KB_CRAWL_PAGES}")
    if (
        not math.isfinite(crawl_delay)
        or crawl_delay < MIN_KB_CRAWL_DELAY_SECONDS
        or crawl_delay > MAX_KB_CRAWL_DELAY_SECONDS
    ):
        raise HTTPException(
            status_code=400,
            detail=f"crawl_delay must be between {MIN_KB_CRAWL_DELAY_SECONDS:g} and "
            f"{MAX_KB_CRAWL_DELAY_SECONDS:g} seconds",
        )


def validate_kb_icon_request(icon: str | None) -> None:
    """Reject unsupported KB icon keys before any create-side effects."""
    try:
        validate_kb_icon(icon)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e


def validate_chunking_strategy(chunking_strategy: str | None) -> None:
    """Validate user-provided chunking strategy names before persistence."""
    from framework.knowledge.chunking import parse_chunking_strategy

    try:
        parse_chunking_strategy(chunking_strategy)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


def validate_chunking_parameters(
    *,
    chunk_size: int,
    overlap_percentage: float,
    chunking_strategy: str | None = None,
) -> None:
    """Validate chunking knobs shared by create and preview endpoints."""
    if chunk_size < MIN_KB_CHUNK_SIZE or chunk_size > MAX_KB_CHUNK_SIZE:
        raise HTTPException(
            status_code=400,
            detail=f"chunk_size must be between {MIN_KB_CHUNK_SIZE} and {MAX_KB_CHUNK_SIZE}",
        )

    if not math.isfinite(overlap_percentage) or overlap_percentage < 0.0 or overlap_percentage >= 1.0:
        raise HTTPException(
            status_code=400,
            detail="overlap_percentage must be between 0.0 and 1.0 (e.g., 0.15 for 15%)",
        )

    validate_chunking_strategy(chunking_strategy)


async def validate_kb_config(
    name: str,
    description: str | None,
    chunk_size: int,
    overlap_percentage: float,
    vector_db_type: str,
    chunking_strategy: str | None = None,
) -> None:
    """
    Validate KB configuration parameters.

    Args:
        name: KB name
        description: KB description (optional)
        chunk_size: Chunk size
        overlap_percentage: Overlap as percentage (0.0-1.0, e.g., 0.15 = 15%)
        vector_db_type: Vector DB type
        chunking_strategy: Optional chunking strategy name

    Raises:
        HTTPException: If validation fails
    """
    # Name validation
    if not name or not name.strip():
        raise HTTPException(status_code=400, detail="KB name is required")

    if len(name) > 255:
        raise HTTPException(status_code=400, detail="KB name must be less than 255 characters")

    if _UNSAFE_KB_NAME_RE.search(name) or name in {".", ".."}:
        raise HTTPException(
            status_code=400,
            detail="KB name cannot contain path separators, dot path segments, or control characters",
        )

    # Description validation (optional but recommended)
    if description and len(description) > 1000:
        raise HTTPException(status_code=400, detail="Description must be less than 1000 characters")

    validate_chunking_parameters(
        chunk_size=chunk_size,
        overlap_percentage=overlap_percentage,
        chunking_strategy=chunking_strategy,
    )

    # Check for duplicate
    from app.endpoints.knowledge_bases.helpers import get_kb_by_name_from_database

    existing_kb = await get_kb_by_name_from_database(name)
    if existing_kb:
        raise HTTPException(status_code=400, detail=f"Knowledge base '{name}' already exists")

    # Vector DB validation (only pgvector supported)
    if vector_db_type != "pgvector":
        raise HTTPException(status_code=400, detail=f"Only 'pgvector' is supported. Got: '{vector_db_type}'")


def resolve_overlap_percentage(
    *,
    chunk_size: int,
    overlap_percentage: float,
    chunk_overlap: int | None = None,
) -> float:
    """Resolve legacy char-based overlap into the percentage stored by KB config."""
    if chunk_overlap is None:
        if not math.isfinite(overlap_percentage):
            raise HTTPException(status_code=400, detail="overlap_percentage must be a finite number")
        return overlap_percentage

    if chunk_size <= 0:
        raise HTTPException(status_code=400, detail="chunk_size must be greater than 0")
    if chunk_overlap < 0:
        raise HTTPException(status_code=400, detail="chunk_overlap must be greater than or equal to 0")
    if chunk_overlap >= chunk_size:
        raise HTTPException(status_code=400, detail="chunk_overlap must be less than chunk_size")

    return chunk_overlap / chunk_size


def parse_url_patterns(patterns: str | None, field_name: str) -> list[str] | None:
    """Parse include/exclude URL pattern lists sent as JSON arrays."""
    if not patterns:
        return None

    try:
        parsed = json.loads(patterns)
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=400, detail=f"Invalid {field_name} JSON: {e}") from e

    if not isinstance(parsed, list):
        raise HTTPException(status_code=400, detail=f"{field_name} must be a JSON array")

    validated: list[str] = []
    seen: set[str] = set()
    for item in parsed:
        if not isinstance(item, str):
            raise HTTPException(status_code=400, detail=f"{field_name} must only contain strings")
        if not item:
            raise HTTPException(status_code=400, detail=f"{field_name} cannot contain empty values")
        if item != item.strip():
            raise HTTPException(status_code=400, detail=f"{field_name} values cannot include surrounding whitespace")
        if len(item) > 200:
            raise HTTPException(status_code=400, detail=f"{field_name} values must be 200 characters or less")
        if item in seen:
            raise HTTPException(status_code=400, detail=f"{field_name} cannot contain duplicate values")
        if len(validated) >= 50:
            raise HTTPException(status_code=400, detail=f"{field_name} may contain at most 50 patterns")
        seen.add(item)
        validated.append(item)

    return validated or None


def apply_adaptive_chunking_defaults(
    source_type: str,
    file_paths: list[str] | None = None,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    overlap_percentage: float = 0.15,
    chunking_strategy: str | None = None,
) -> tuple[int, float, str]:
    """
    Apply adaptive chunking defaults based on content type.

    Only overrides chunk_size and strategy if user left defaults unchanged.
    overlap_percentage is always passed through (user controls this).

    Args:
        source_type: Source type (file, pdf, docx, website, etc.)
        file_paths: Optional file paths for analysis
        chunk_size: Current chunk size
        overlap_percentage: Overlap as percentage (0.15 = 15%)
        chunking_strategy: Current chunking strategy

    Returns:
        Tuple of (chunk_size, overlap_percentage, chunking_strategy)
    """
    # Only override if using defaults
    using_defaults = chunk_size == DEFAULT_CHUNK_SIZE and not chunking_strategy

    if not using_defaults:
        # User has customized - don't override
        return chunk_size, overlap_percentage, chunking_strategy or "recursive"

    # Analyze files if provided
    if file_paths:
        ext_counts: dict[str, int] = {}
        total_size = 0

        for p in file_paths:
            with contextlib.suppress(Exception):
                total_size += Path(p).stat().st_size

            try:
                ext = Path(p).suffix.lower().lstrip(".")
                if ext:
                    ext_counts[ext] = ext_counts.get(ext, 0) + 1
            except (ValueError, OSError):
                pass

        # Find predominant extension
        predominant_ext = ""
        if ext_counts:
            predominant_ext = max(ext_counts.items(), key=lambda kv: kv[1])[0]

        # Apply heuristics (optimize chunk_size and strategy, keep user's overlap_percentage)
        if predominant_ext in ("md", "markdown"):
            return 1000, overlap_percentage, "markdown"
        elif predominant_ext in ("html", "htm"):
            return DEFAULT_CHUNK_SIZE, overlap_percentage, "html"
        elif predominant_ext in ("json",):
            return 800, overlap_percentage, "json"
        elif predominant_ext in ("csv",):
            return 800, overlap_percentage, "character"
        elif predominant_ext in ("pdf", "doc", "docx", "rtf"):
            return 1400, overlap_percentage, "recursive"
        elif predominant_ext in ("py", "js", "ts", "java", "cpp", "c", "go", "rs"):
            return 1500, overlap_percentage, "code"

        # Check corpus size
        size_mb = total_size / (1024 * 1024) if total_size else 0
        if size_mb > 50:
            # Large corpus - increase chunk size moderately
            chunk_size = min(2000, max(chunk_size, 1500))
            return chunk_size, overlap_percentage, "recursive"

    # Website defaults
    if source_type == "website":
        return DEFAULT_CHUNK_SIZE, overlap_percentage, "html"

    # Default for generic files
    return DEFAULT_CHUNK_SIZE, overlap_percentage, "recursive"


def create_kb_instance(
    name: str,
    description: str,
    source_paths: list[str],
    source_type: str,
    tags_list: list[str],
    group: str,
    icon: str | None,
    icon_color: str | None,
    animation_type: str | None,
    chunk_size: int,
    overlap_percentage: float,
    chunking_strategy: str | None,
    vector_db_type: str,
    kb_meta: dict[str, Any] | None,
    # Advanced features (implicit enable if provided)
    chunk_context_model: str | None,
    enrichment_schema: Any | None,
    multi_vector_fields: list[str] | None,
    reranker_model: str | None,
    default_title_alpha: float | None,
    default_field_alphas_map: dict[str, float] | None,
    # Ownership / Tenant
    is_public: bool = False,
    created_by_user_id: str | None = None,
    tenant: str | None = None,
    **kwargs,
) -> KnowledgeBase:
    """
    Create KnowledgeBase instance with all configuration.

    Implicit enable pattern: KnowledgeBase.__init__ derives enable flags from models/schemas.
    No redundant enable flag computation here - single source of truth in KnowledgeBase.

    Returns:
        Configured KnowledgeBase instance (not yet saved to database)
    """
    return KnowledgeBase(
        name=name,
        description=description,
        source_paths=source_paths,
        is_public=is_public,
        created_by_user_id=created_by_user_id,
        tenant=tenant,
        # Basic config
        tags=tags_list,
        group=group,
        icon=icon or "circle_stack",
        icon_color=icon_color or "blue",
        icon_variant="outline",
        animation_type=animation_type or "none",
        source_type=source_type,
        chunk_size=chunk_size,
        overlap_percentage=overlap_percentage,
        chunking_strategy=chunking_strategy,
        vector_db_type=vector_db_type or "pgvector",
        kb_metadata=kb_meta,
        chunk_context_model=chunk_context_model,
        enrichment_schema=enrichment_schema,
        contextual_mode="field",
        multi_vector_fields=multi_vector_fields,
        default_title_alpha=default_title_alpha,
        default_field_alphas=default_field_alphas_map,
        reranker_model=reranker_model,
        **kwargs,
    )


async def process_and_index_kb(
    kb: KnowledgeBase,
    saved_files: list[str],
    vector_db_type: str,
    tenant: str,
) -> dict[str, Any]:
    """
    Process files, upload to S3, and index in PGVector.

    Enrichment is integrated into the chunking pipeline (before embedding).

    Args:
        kb: KnowledgeBase instance to process
        saved_files: List of local file paths
        vector_db_type: Vector DB type
        tenant: Tenant name for S3 bucket scoping

    Returns:
        Processing result dict with file count and status
    """
    if vector_db_type != "pgvector" or not saved_files:
        # Non-PGVector path or no files (e.g., website crawl)
        logger.warning("Non-PGVector processing not fully implemented in new flow")
        return {
            "files_uploaded": 0,
            "status": "completed",
        }

    s3_service = get_s3_service(tenant)

    logger.info(f"Uploading {len(saved_files)} files to S3 for KB '{kb.name}'")

    # Upload files to S3
    s3_keys = []
    for file_path in saved_files:
        try:
            s3_key, etag = await s3_service.upload_kb_file(
                kb_id=kb.id, local_file_path=file_path, original_filename=Path(file_path).name
            )
            s3_keys.append(s3_key)
            logger.info(f"Uploaded {Path(file_path).name} → {s3_key}")
        except OSError as e:
            logger.error(f"Failed to upload {file_path} to S3: {e}", exc_info=True)

    # Save KB metadata to database
    await kb.save_to_database()
    logger.info(f"Saved KB '{kb.name}' metadata to database")

    # Initialize KB (this calls build_or_load which processes from source_paths)
    await kb.initialize()
    logger.info(f"KB '{kb.name}' initialized and indexed from source_paths")

    # NOTE: We skip the incremental S3 processing loop to avoid double-processing
    # build_or_load() already processed all files from source_paths
    # The incremental loop is only needed for refresh operations, not initial creation

    logger.info(f"PGVector KB '{kb.name}' indexed with {len(saved_files)} files")

    return {
        "files_uploaded": len(s3_keys),
        "status": "completed",
    }


def parse_json_field(field_value: str | None, field_name: str) -> Any:
    """
    Parse JSON string field safely.

    Args:
        field_value: JSON string value
        field_name: Field name for error messages

    Returns:
        Parsed JSON value

    Raises:
        HTTPException: If JSON is invalid
    """
    if not field_value or not field_value.strip():
        return None

    try:
        return json.loads(field_value)
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=400, detail=f"Invalid JSON in {field_name}: {e.msg}") from e


def parse_multi_vector_fields(multi_vector_fields: str | None) -> list[str] | None:
    """
    Parse and validate multi_vector_fields JSON array.

    Args:
        multi_vector_fields: JSON array string

    Returns:
        List of field names or None

    Raises:
        HTTPException: If invalid format
    """
    if not multi_vector_fields or not multi_vector_fields.strip():
        return None

    parsed = parse_json_field(multi_vector_fields, "multi_vector_fields")

    if parsed is None:
        return None

    # Strict validation
    if not isinstance(parsed, list):
        raise HTTPException(
            status_code=400, detail='multi_vector_fields must be a JSON array (e.g., ["title","summary"])'
        )

    if not all(isinstance(x, str) for x in parsed):
        raise HTTPException(status_code=400, detail="multi_vector_fields must be an array of strings")

    return parsed


def parse_field_alphas(default_field_alphas: str | None) -> dict[str, float] | None:
    """
    Parse and validate field_alphas JSON object.

    Args:
        default_field_alphas: JSON object string

    Returns:
        Dict of field weights or None

    Raises:
        HTTPException: If invalid format or values out of range
    """
    if not default_field_alphas or not default_field_alphas.strip():
        return None

    parsed = parse_json_field(default_field_alphas, "default_field_alphas")

    if parsed is None:
        return None

    if not isinstance(parsed, dict):
        raise HTTPException(
            status_code=400, detail="default_field_alphas must be a JSON object mapping field -> number"
        )

    # Validate each value is a number between 0 and 1
    result = {}
    for k, v in parsed.items():
        try:
            fv = float(v)
            if not math.isfinite(fv) or fv < 0.0 or fv > 1.0:
                raise ValueError()
            result[str(k)] = fv
        except (ValueError, TypeError) as e:
            raise HTTPException(
                status_code=400, detail=f"default_field_alphas['{k}'] must be a number between 0 and 1"
            ) from e

    return result


async def generate_kb_description_if_missing(
    description: str | None,
    enable_llm_enrichment: bool,
    saved_files: list[str],
    tenant_id: str | None = None,
) -> str:
    """
    Auto-generate KB description if missing and enrichment is enabled.

    Args:
        description: Current description (may be None/empty)
        enable_llm_enrichment: Whether LLM enrichment is enabled
        saved_files: List of file paths for analysis

    Returns:
        Description (original or generated)
    """
    if description and description.strip():
        return description

    if not enable_llm_enrichment or not saved_files:
        return description or ""

    try:
        from config.settings import DEFAULT_ENRICHMENT_LLM_MODEL, DEFAULT_ENRICHMENT_LLM_TEMPERATURE
        from framework.llm.litellm_service import LiteLLMService
        from framework.observability.usage_context import SYSTEM_USAGE_AGENT_NAME, LLMUsageContext

        llm_service = ServiceRegistry.get("llm_service", LiteLLMService)

        # Sample file names for context
        file_list_preview = "\n".join([f"- {Path(p).name}" for p in saved_files[:20]])

        prompt = (
            "You are summarizing a knowledge base composed of uploaded documents.\n"
            "Write a concise 2-4 sentence description suitable for end-users.\n"
            "Focus on what kinds of information the KB contains.\n\n"
            f"Files (sample):\n{file_list_preview}\n\n"
            "Return only the description."
        )

        completion = await llm_service.create_chat_completion(
            messages=[{"role": "user", "content": prompt}],
            model=DEFAULT_ENRICHMENT_LLM_MODEL,
            temperature=DEFAULT_ENRICHMENT_LLM_TEMPERATURE,
            stream=False,
            tenant_id=tenant_id,
            context=LLMUsageContext(agent_name=SYSTEM_USAGE_AGENT_NAME),
        )

        if completion and hasattr(completion, "choices") and completion.choices:
            generated = (completion.choices[0].message.content or "").strip()
            if generated:
                logger.info(f"Auto-generated KB description: {generated[:100]}...")
                return generated

    except (ConnectionError, TimeoutError, ValueError) as e:
        logger.warning(f"Failed to auto-generate KB description: {e}")

    return description or ""


async def assign_kb_to_main_agent(kb_id: str) -> None:
    """Assign a newly created KB to the MainAgent via agent_knowledge_bases junction table."""
    from sqlalchemy import text

    from framework.database.connection import get_database

    db = await get_database()
    async with db.async_session_factory() as session:
        main_agent_id = await session.scalar(
            text(
                "SELECT id FROM agents WHERE name = 'MainAgent' AND is_system_agent = true AND is_active = true LIMIT 1"
            )
        )
        if not main_agent_id:
            logger.warning("MainAgent not found in database, skipping KB assignment")
            return

    await db.assign_knowledge_base(main_agent_id, kb_id)
    logger.info(f"Assigned KB {kb_id} to MainAgent ({main_agent_id})")


async def register_kb_in_registry(kb: KnowledgeBase) -> None:
    """
    Register KB in in-process registry for immediate availability.

    Args:
        kb: KnowledgeBase instance
    """
    try:
        await kb_registry.register(kb, auto_initialize=False)
        logger.info(f"Registered KB '{kb.name}' (ID: {kb.id}) in registry")
    except (RuntimeError, OSError) as e:
        logger.warning(f"Failed to register KB in registry: {e}")


__all__ = [
    "validate_kb_config",
    "validate_chunking_parameters",
    "validate_chunking_strategy",
    "apply_adaptive_chunking_defaults",
    "create_kb_instance",
    "process_and_index_kb",
    "parse_json_field",
    "parse_multi_vector_fields",
    "parse_field_alphas",
    "resolve_overlap_percentage",
    "parse_url_patterns",
    "validate_website_crawl_config",
    "generate_kb_description_if_missing",
    "assign_kb_to_main_agent",
    "register_kb_in_registry",
]
