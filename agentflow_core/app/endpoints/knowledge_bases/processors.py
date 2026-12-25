"""
Shared KB Processing Logic

Common functions used by both file and URL KB creation endpoints.
Reduces code duplication and centralizes business logic.
"""

import json
import math
import re
from typing import Any

from fastapi import HTTPException, status
from pydantic import ValidationError

from agentflow_core.app.api_errors import ApiError
from agentflow_core.config.settings import DEFAULT_EMBEDDING_MODEL
from agentflow_core.error_codes import ErrorCode
from agentflow_core.knowledge.chunking import parse_chunking_strategy
from agentflow_core.knowledge.constants import (
    MAX_CONFIGURABLE_CHUNK_SIZE,
    MAX_KB_CRAWL_DEPTH,
    MAX_KB_CRAWL_PAGES,
    MIN_CONFIGURABLE_CHUNK_SIZE,
    MIN_KB_CRAWL_DEPTH,
)
from agentflow_core.knowledge.icon_contract import validate_kb_icon
from agentflow_core.knowledge.kb_catalog_reads import knowledge_base_name_exists
from agentflow_core.knowledge.kb_config import KB_VECTOR_FIELDS
from agentflow_core.knowledge.sources.website import MAX_CRAWL_DELAY_SECONDS
from agentflow_core.llm.tenant_model_policy import TenantModelPolicyError
from agentflow_core.llm.tenant_resolution import resolve_tenant_model, validate_tenant_embedding_model
from agentflow_core.models.enums import AnimationType
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.utils.json_types import JsonObject

_UNSAFE_KB_NAME_RE = re.compile(r"[/\\\x00-\x1f]")
MIN_KB_CHUNK_SIZE = MIN_CONFIGURABLE_CHUNK_SIZE
MAX_KB_CHUNK_SIZE = MAX_CONFIGURABLE_CHUNK_SIZE
MIN_KB_CRAWL_DELAY_SECONDS = 0.0
MAX_KB_CRAWL_DELAY_SECONDS = MAX_CRAWL_DELAY_SECONDS


def validate_website_crawl_config(max_crawl_depth: int, max_crawl_pages: int, crawl_delay: float) -> None:
    """Validate website crawling controls shared by create and preview endpoints."""
    if max_crawl_depth < MIN_KB_CRAWL_DEPTH or max_crawl_depth > MAX_KB_CRAWL_DEPTH:
        raise ApiError(
            400,
            ErrorCode.KNOWLEDGE_BASE_CRAWL_DEPTH_INVALID,
            f"max_crawl_depth must be between {MIN_KB_CRAWL_DEPTH} and {MAX_KB_CRAWL_DEPTH}",
        )
    if max_crawl_pages < 1 or max_crawl_pages > MAX_KB_CRAWL_PAGES:
        raise ApiError(
            400,
            ErrorCode.KNOWLEDGE_BASE_CRAWL_PAGES_INVALID,
            f"max_crawl_pages must be between 1 and {MAX_KB_CRAWL_PAGES}",
        )
    if (
        not math.isfinite(crawl_delay)
        or crawl_delay < MIN_KB_CRAWL_DELAY_SECONDS
        or crawl_delay > MAX_KB_CRAWL_DELAY_SECONDS
    ):
        raise ApiError(
            400,
            ErrorCode.KNOWLEDGE_BASE_CRAWL_DELAY_INVALID,
            f"crawl_delay must be between {MIN_KB_CRAWL_DELAY_SECONDS:g} and {MAX_KB_CRAWL_DELAY_SECONDS:g} seconds",
        )


def validate_kb_icon_request(icon: str | None) -> None:
    """Reject unsupported KB icon keys before any create-side effects."""
    try:
        validate_kb_icon(icon)
    except ValueError as e:
        raise ApiError(422, ErrorCode.KNOWLEDGE_BASE_ICON_INVALID, str(e)) from e


def validate_kb_animation_type(value: str | None) -> str | None:
    """Return the canonical animation type, rejecting values outside ``AnimationType``."""
    if value is None:
        return None
    try:
        return AnimationType(value).value
    except ValueError as e:
        supported = ", ".join(sorted(member.value for member in AnimationType))
        raise ValueError(f"animation_type must be one of: {supported}; got {value!r}") from e


def validate_kb_animation_type_request(animation_type: str | None) -> None:
    """Reject unsupported KB animation types before any create-side effects."""
    try:
        validate_kb_animation_type(animation_type)
    except ValueError as e:
        raise ApiError(422, ErrorCode.KNOWLEDGE_BASE_ANIMATION_INVALID, str(e)) from e


def validate_chunking_strategy(chunking_strategy: str | None) -> None:
    """Validate user-provided chunking strategy names before persistence."""

    try:
        parse_chunking_strategy(chunking_strategy)
    except ValueError as e:
        raise ApiError(400, ErrorCode.KNOWLEDGE_BASE_CHUNKING_STRATEGY_INVALID, str(e)) from e


def validate_chunking_parameters(
    *,
    chunk_size: int | None,
    overlap_percentage: float,
    chunking_strategy: str | None = None,
) -> None:
    """Validate chunking knobs shared by create and preview endpoints.

    ``chunk_size=None`` means "auto" (per-file-type YAML default sizes); the
    range check applies only to explicit sizes.
    """
    if chunk_size is not None and (chunk_size < MIN_KB_CHUNK_SIZE or chunk_size > MAX_KB_CHUNK_SIZE):
        raise ApiError(
            400,
            ErrorCode.KNOWLEDGE_BASE_CHUNK_SIZE_INVALID,
            f"chunk_size must be between {MIN_KB_CHUNK_SIZE} and {MAX_KB_CHUNK_SIZE}",
        )

    if not math.isfinite(overlap_percentage) or overlap_percentage < 0.0 or overlap_percentage >= 1.0:
        raise ApiError(
            400,
            ErrorCode.KNOWLEDGE_BASE_CHUNK_OVERLAP_INVALID,
            "overlap_percentage must be between 0.0 and 1.0 (e.g., 0.15 for 15%)",
        )

    validate_chunking_strategy(chunking_strategy)


async def validate_kb_config(
    name: str,
    description: str | None,
    chunk_size: int | None,
    overlap_percentage: float,
    vector_db_type: str,
    chunking_strategy: str | None = None,
    owner_scope: ScopeRef | None = None,
    check_name_uniqueness: bool = True,
) -> None:
    """
    Validate KB configuration parameters.

    Args:
        name: KB name
        description: KB description (optional)
        chunk_size: Chunk size (None = auto per-file-type sizing)
        overlap_percentage: Overlap as percentage (0.0-1.0, e.g., 0.15 = 15%)
        vector_db_type: Vector DB type
        chunking_strategy: Optional chunking strategy name

    Raises:
        HTTPException: If validation fails
    """
    # Name validation
    if not name or not name.strip():
        raise ApiError(400, ErrorCode.KNOWLEDGE_BASE_NAME_INVALID, "KB name is required")

    if len(name) > 255:
        raise ApiError(400, ErrorCode.KNOWLEDGE_BASE_NAME_INVALID, "KB name must be less than 255 characters")

    if _UNSAFE_KB_NAME_RE.search(name) or name in {".", ".."}:
        raise ApiError(
            400,
            ErrorCode.KNOWLEDGE_BASE_NAME_INVALID,
            "KB name cannot contain path separators, dot path segments, or control characters",
        )

    # Description validation (optional but recommended)
    if description and len(description) > 1000:
        raise ApiError(
            400, ErrorCode.KNOWLEDGE_BASE_DESCRIPTION_TOO_LONG, "Description must be less than 1000 characters"
        )

    validate_chunking_parameters(
        chunk_size=chunk_size,
        overlap_percentage=overlap_percentage,
        chunking_strategy=chunking_strategy,
    )

    if check_name_uniqueness and await knowledge_base_name_exists(name, owner_scope=owner_scope):
        raise ApiError(400, ErrorCode.KNOWLEDGE_BASE_NAME_TAKEN, f"Knowledge base '{name}' already exists")

    # Vector DB validation (only pgvector supported)
    if vector_db_type != "pgvector":
        raise ApiError(
            400,
            ErrorCode.KNOWLEDGE_BASE_VECTOR_STORE_UNSUPPORTED,
            f"Only 'pgvector' is supported. Got: '{vector_db_type}'",
        )


async def resolve_kb_embedding_model(model: str | None, tenant_id: str) -> str:
    """The embedding model a new KB stores: the requested model, else the tenant's default embedding model.

    A requested model is validated as a KB-pinned model (422 when the tenant cannot index with it); it is never
    replaced. Without a request the tenant model waterfall resolves the platform default embedding model.
    """

    if model is not None and (not model or model != model.strip()):
        raise ApiError(
            422, ErrorCode.KNOWLEDGE_BASE_EMBEDDING_MODEL_INVALID, "embedding_model must be a non-empty model id."
        )
    try:
        if model is not None:
            await validate_tenant_embedding_model(tenant_id, model)
            return model
        return (await resolve_tenant_model(tenant_id, DEFAULT_EMBEDDING_MODEL, allow_fallback=True)).model
    except TenantModelPolicyError as e:
        raise ApiError(422, ErrorCode.KNOWLEDGE_BASE_EMBEDDING_MODEL_INVALID, str(e)) from e


def knowledge_base_settings_error(exc: ValidationError) -> HTTPException:
    """A 422 naming each creation setting the knowledge-base settings model rejected."""
    problems = "; ".join(
        f"{'.'.join(str(part) for part in error['loc']) or 'settings'}: {error['msg']}" for error in exc.errors()
    )
    return ApiError(422, ErrorCode.KNOWLEDGE_BASE_SETTINGS_INVALID, f"Invalid knowledge base settings: {problems}")


def resolve_overlap_percentage(
    *,
    chunk_size: int | None,
    overlap_percentage: float,
    chunk_overlap: int | None = None,
) -> float:
    """Resolve legacy char-based overlap into the percentage stored by KB config."""
    if chunk_overlap is None:
        if not math.isfinite(overlap_percentage):
            raise ApiError(
                400, ErrorCode.KNOWLEDGE_BASE_CHUNK_OVERLAP_INVALID, "overlap_percentage must be a finite number"
            )
        return overlap_percentage

    if chunk_size is None:
        raise ApiError(
            422,
            ErrorCode.KNOWLEDGE_BASE_CHUNK_OVERLAP_INVALID,
            "chunk_overlap requires an explicit chunk_size; with auto chunk sizing "
            "(chunk_size omitted or null) send overlap_percentage instead",
        )
    if chunk_size <= 0:
        raise ApiError(400, ErrorCode.KNOWLEDGE_BASE_CHUNK_SIZE_INVALID, "chunk_size must be greater than 0")
    if chunk_overlap < 0:
        raise ApiError(
            400, ErrorCode.KNOWLEDGE_BASE_CHUNK_OVERLAP_INVALID, "chunk_overlap must be greater than or equal to 0"
        )
    if chunk_overlap >= chunk_size:
        raise ApiError(
            400, ErrorCode.KNOWLEDGE_BASE_CHUNK_OVERLAP_INVALID, "chunk_overlap must be less than chunk_size"
        )

    return chunk_overlap / chunk_size


def parse_url_patterns(patterns: str | None, field_name: str) -> list[str] | None:
    """Parse include/exclude URL pattern lists sent as JSON arrays."""
    if not patterns:
        return None

    try:
        parsed = json.loads(patterns)
    except json.JSONDecodeError as e:
        raise ApiError(400, ErrorCode.KNOWLEDGE_BASE_FILE_PATTERNS_INVALID, f"Invalid {field_name} JSON: {e}") from e

    if not isinstance(parsed, list):
        raise ApiError(400, ErrorCode.KNOWLEDGE_BASE_FILE_PATTERNS_INVALID, f"{field_name} must be a JSON array")

    validated: list[str] = []
    seen: set[str] = set()
    for item in parsed:
        if not isinstance(item, str):
            raise ApiError(
                400, ErrorCode.KNOWLEDGE_BASE_FILE_PATTERNS_INVALID, f"{field_name} must only contain strings"
            )
        if not item:
            raise ApiError(
                400, ErrorCode.KNOWLEDGE_BASE_FILE_PATTERNS_INVALID, f"{field_name} cannot contain empty values"
            )
        if item != item.strip():
            raise ApiError(
                400,
                ErrorCode.KNOWLEDGE_BASE_FILE_PATTERNS_INVALID,
                f"{field_name} values cannot include surrounding whitespace",
            )
        if len(item) > 200:
            raise ApiError(
                400,
                ErrorCode.KNOWLEDGE_BASE_FILE_PATTERNS_INVALID,
                f"{field_name} values must be 200 characters or less",
            )
        if item in seen:
            raise ApiError(
                400, ErrorCode.KNOWLEDGE_BASE_FILE_PATTERNS_INVALID, f"{field_name} cannot contain duplicate values"
            )
        if len(validated) >= 50:
            raise ApiError(
                400, ErrorCode.KNOWLEDGE_BASE_FILE_PATTERNS_INVALID, f"{field_name} may contain at most 50 patterns"
            )
        seen.add(item)
        validated.append(item)

    return validated or None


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
        raise ApiError(
            400, ErrorCode.KNOWLEDGE_BASE_SETTINGS_JSON_INVALID, f"Invalid JSON in {field_name}: {e.msg}"
        ) from e


def parse_kb_metadata_field(field_value: str | None) -> JsonObject | None:
    """Parse tenant metadata while reserving ownership receipts for trusted code."""
    parsed = parse_json_field(field_value, "kb_metadata")
    if parsed is None:
        return None
    if not isinstance(parsed, dict):
        raise ApiError(400, ErrorCode.KNOWLEDGE_BASE_METADATA_INVALID, "kb_metadata must be a JSON object")
    reserved = sorted(
        key for key in parsed if isinstance(key, str) and (key == "managed_by" or key.startswith("ownership_"))
    )
    if reserved:
        raise ApiError(400, ErrorCode.KNOWLEDGE_BASE_METADATA_INVALID, "kb_metadata contains reserved ownership keys")
    return parsed


def _reject_unknown_vector_fields(request_field: str, names: list[str]) -> None:
    unknown = sorted(set(names) - set(KB_VECTOR_FIELDS))
    if unknown:
        raise ApiError(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            ErrorCode.KNOWLEDGE_BASE_VECTOR_FIELD_INVALID,
            f"{request_field} may only name the vector fields {', '.join(KB_VECTOR_FIELDS)}.",
            {"field": request_field, "unknown": list(unknown), "allowed": list(KB_VECTOR_FIELDS)},
        )


def parse_multi_vector_fields(multi_vector_fields: str | None) -> list[str] | None:
    """
    Parse and validate multi_vector_fields JSON array.

    Args:
        multi_vector_fields: JSON array string

    Returns:
        List of field names or None

    Raises:
        HTTPException: If invalid format
        ApiError: 422 when a name is outside ``KB_VECTOR_FIELDS``
    """
    if not multi_vector_fields or not multi_vector_fields.strip():
        return None

    parsed = parse_json_field(multi_vector_fields, "multi_vector_fields")

    if parsed is None:
        return None

    # Strict validation
    if not isinstance(parsed, list):
        raise ApiError(
            400,
            ErrorCode.KNOWLEDGE_BASE_VECTOR_FIELD_INVALID,
            'multi_vector_fields must be a JSON array (e.g., ["title","description"])',
        )

    if not all(isinstance(x, str) for x in parsed):
        raise ApiError(
            400, ErrorCode.KNOWLEDGE_BASE_VECTOR_FIELD_INVALID, "multi_vector_fields must be an array of strings"
        )

    _reject_unknown_vector_fields("multi_vector_fields", parsed)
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
        ApiError: 422 when a key is outside ``KB_VECTOR_FIELDS``
    """
    if not default_field_alphas or not default_field_alphas.strip():
        return None

    parsed = parse_json_field(default_field_alphas, "default_field_alphas")

    if parsed is None:
        return None

    if not isinstance(parsed, dict):
        raise ApiError(
            400,
            ErrorCode.KNOWLEDGE_BASE_FIELD_WEIGHTS_INVALID,
            "default_field_alphas must be a JSON object mapping field -> number",
        )
    _reject_unknown_vector_fields("default_field_alphas", list(parsed))

    # Validate each value is a number between 0 and 1
    result = {}
    for k, v in parsed.items():
        try:
            fv = float(v)
            if not math.isfinite(fv) or fv < 0.0 or fv > 1.0:
                raise ValueError()
            result[str(k)] = fv
        except (ValueError, TypeError) as e:
            raise ApiError(
                400,
                ErrorCode.KNOWLEDGE_BASE_FIELD_WEIGHTS_INVALID,
                f"default_field_alphas['{k}'] must be a number between 0 and 1",
            ) from e

    return result


__all__ = [
    "validate_kb_config",
    "validate_chunking_parameters",
    "validate_chunking_strategy",
    "parse_json_field",
    "parse_kb_metadata_field",
    "parse_multi_vector_fields",
    "parse_field_alphas",
    "resolve_overlap_percentage",
    "parse_url_patterns",
    "validate_website_crawl_config",
]
