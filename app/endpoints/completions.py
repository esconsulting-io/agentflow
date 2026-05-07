# pyright: reportArgumentType=false
"""
LLM completion endpoints

Provides synchronous completion endpoints under /api/v1/completions/.
For async/batch processing, use /api/v1/batches.
"""

from __future__ import annotations

from typing import Any
import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel, Field
import sqlalchemy.exc as sa_exc

# Import chat-related models and functions from llm.py
from app.endpoints.llm import (
    AutocompleteRequest,
    AutocompleteResponse,
    LLMChatRequest,
    LLMRecommendRequest,
    autocomplete_prompt,
    llm_chat,
    llm_recommend,
)
from app.middleware.auth0_middleware import Auth0User, get_current_user
from config.settings import (
    DEFAULT_AGENT_LLM_MODEL,
    DEFAULT_AGENT_LLM_TEMPERATURE,
    DEFAULT_AGENT_MAX_TOKENS,
)
from framework.batch.job_store import JobMetadata, create_job, find_job_by_idempotency_key
from framework.batch.models import (
    CompletionRequest,
    OperationItemModel,
    OperationJobResponse,
)
from framework.batch.provider_batches import (
    ProviderBatchError,
    is_provider_batch_request,
    validate_provider_batch_request,
)
from framework.llm.task_executor import execute_operation
from framework.logging.enhanced_logger import get_logger

router = APIRouter(
    prefix="/completions",
    tags=["completions"],
)
logger = get_logger()

# Constants
MAX_SYNC_ITEMS = 50
MAX_RESULTS_LIMIT = 10_000


# =============================================================================
# Shared Models and Helpers
# =============================================================================


class OperationRunResponse(BaseModel):
    results: list[dict[str, Any]]
    model: str


def _tenant_id(user: Auth0User) -> str | None:
    return user.tenant_name


def _user_id(user: Auth0User) -> str | None:
    return user.auth0_user_id


async def _execute_sync_request(
    request: CompletionRequest,
    current_user: Auth0User,
) -> OperationRunResponse:
    if len(request.items) > MAX_SYNC_ITEMS:
        raise HTTPException(
            status_code=400,
            detail=f"Too many items ({len(request.items)}). Maximum {MAX_SYNC_ITEMS} for /run.",
        )

    config = request.to_config()
    results = await execute_operation(
        config,
        tenant_id=_tenant_id(current_user),
        max_concurrent=request.max_concurrent or 10,
    )

    return OperationRunResponse(results=results, model=config.model or DEFAULT_AGENT_LLM_MODEL)


async def _submit_async_request(
    request: CompletionRequest,
    background_tasks: BackgroundTasks,
    current_user: Auth0User,
    idempotency_key: str | None = None,
) -> OperationJobResponse:
    del background_tasks
    tenant = _tenant_id(current_user)
    user_id = _user_id(current_user)
    if is_provider_batch_request(request):
        try:
            await validate_provider_batch_request(request, tenant)
        except (ProviderBatchError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    if idempotency_key:
        existing = await find_job_by_idempotency_key(
            user_id=user_id,
            tenant_id=tenant,
            idempotency_key=idempotency_key,
        )
        if existing:
            return OperationJobResponse(
                id=existing["id"],
                status=existing["status"],
                total_items=existing["total_items"],
            )

    job_id = str(uuid.uuid4())
    items_serialized = request.serialized_items()
    metadata = JobMetadata(
        operation=request.operation,
        config=request.serialized_config(),
        tenant_id=tenant,
        idempotency_key=idempotency_key,
    )

    try:
        await create_job(
            job_id=job_id,
            user_id=user_id,
            items=items_serialized,
            metadata=metadata,
        )
    except sa_exc.IntegrityError:
        if idempotency_key:
            existing = await find_job_by_idempotency_key(
                user_id=user_id,
                tenant_id=tenant,
                idempotency_key=idempotency_key,
            )
            if existing:
                return OperationJobResponse(
                    id=existing["id"],
                    status=existing["status"],
                    total_items=existing["total_items"],
                )
        raise

    return OperationJobResponse(id=job_id, total_items=len(request.items))


# Expose helpers for other modules (batches.py, files.py)
run_sync_operation = _execute_sync_request
submit_async_operation = _submit_async_request


# =============================================================================
# Task-Specific Models and Converters
# =============================================================================


class LabelRequest(BaseModel):
    items: list[OperationItemModel]
    categories: list[str] | None = Field(
        default=None, description="List of valid category names. Model will be constrained to these."
    )
    multi_label: bool = Field(default=False, description="If true, allow multiple labels per item.")
    template: str | None = Field(default=None, description="Name from LABELING_TEMPLATES (e.g., 'email_category')")
    system_prompt: str | None = Field(default=None, description="Override default system prompt (advanced)")
    user_prompt_template: str | None = Field(default=None, description="Override default user prompt (advanced)")
    response_format: dict[str, Any] | None = None
    model: str | None = None
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=None, ge=1)
    max_concurrent: int | None = Field(default=None, ge=1, le=100)


def _label_request_to_operation(request: LabelRequest) -> CompletionRequest:
    """Forward `LabelRequest` fields to `CompletionRequest`.

    The classification prompt + response_format defaults live in
    `CompletionRequest._build_baked_prompts` so the sync `/completions/label`
    endpoint and the batch API path can't drift on guard conditions or
    fallback wording. Explicit overrides on the request still win.
    """
    return CompletionRequest(
        operation="label",
        items=request.items,
        categories=request.categories,
        multi_label=request.multi_label,
        template=request.template,
        system_prompt=request.system_prompt,
        user_prompt_template=request.user_prompt_template,
        response_format=request.response_format,
        model=request.model or DEFAULT_AGENT_LLM_MODEL,
        temperature=request.temperature if request.temperature is not None else DEFAULT_AGENT_LLM_TEMPERATURE,
        max_tokens=request.max_tokens if request.max_tokens is not None else DEFAULT_AGENT_MAX_TOKENS,
        max_concurrent=request.max_concurrent,
    )


class SummarizeRequest(BaseModel):
    items: list[OperationItemModel]
    summary_instructions: str = Field(
        default="Provide a concise summary of the content.",
        description="Instructions injected into the prompt.",
    )
    response_format: dict[str, Any] | None = Field(
        default=None,  # Don't force JSON by default - plain text summaries are more natural
        description="Optional JSON schema for structured summaries.",
    )
    model: str | None = None
    temperature: float | None = Field(default=0.3, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=None, ge=1)  # Let model use sensible default
    max_concurrent: int | None = Field(default=None, ge=1, le=100)


def _summarize_request_to_operation(request: SummarizeRequest) -> CompletionRequest:
    system_prompt = "You are a concise summarization assistant."
    user_template = (
        f"{{content}}\n\nInstructions:\n{request.summary_instructions}\nReturn the summary as short paragraphs."
    )
    return CompletionRequest(
        operation="summarize",
        items=request.items,
        system_prompt=system_prompt,
        user_prompt_template=user_template,
        response_format=request.response_format,
        model=request.model or DEFAULT_AGENT_LLM_MODEL,
        temperature=request.temperature if request.temperature is not None else DEFAULT_AGENT_LLM_TEMPERATURE,
        max_tokens=request.max_tokens if request.max_tokens is not None else DEFAULT_AGENT_MAX_TOKENS,
        max_concurrent=request.max_concurrent,
    )


class ExtractRequest(BaseModel):
    items: list[OperationItemModel]
    extraction_instructions: str = Field(
        default="Extract the key facts and return as JSON.",
        description="Instructions describing the structured output.",
    )
    response_format: dict[str, Any] = Field(
        default_factory=lambda: {"type": "json_object"},
        description="JSON schema or mode for extraction.",
    )
    model: str | None = None
    temperature: float | None = Field(default=0.0, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=DEFAULT_AGENT_MAX_TOKENS, ge=1)
    max_concurrent: int | None = Field(default=None, ge=1, le=100)


def _extract_request_to_operation(request: ExtractRequest) -> CompletionRequest:
    system_prompt = (
        "You are a precise information extraction assistant. Return only valid JSON that matches the requested format."
    )
    user_template = f"{{content}}\n\nFollow these instructions:\n{request.extraction_instructions}"
    return CompletionRequest(
        operation="extract",
        items=request.items,
        system_prompt=system_prompt,
        user_prompt_template=user_template,
        response_format=request.response_format,
        model=request.model or DEFAULT_AGENT_LLM_MODEL,
        temperature=request.temperature if request.temperature is not None else 0.0,
        max_tokens=request.max_tokens if request.max_tokens is not None else DEFAULT_AGENT_MAX_TOKENS,
        max_concurrent=request.max_concurrent,
    )


class EnrichmentRequest(BaseModel):
    items: list[OperationItemModel]
    fields: list[dict[str, Any]] = Field(
        ...,
        description="Field definitions compatible with EnrichmentSchema.",
    )
    runtime_categories: dict[str, list[str]] | None = None
    include_context: bool | None = None
    model: str | None = None
    temperature: float | None = None
    max_tokens: int | None = None
    max_concurrent: int | None = Field(default=None, ge=1, le=100)


def _build_enrichment_operation(request: EnrichmentRequest) -> CompletionRequest:
    return CompletionRequest(
        operation="enrich",
        items=request.items,
        fields=request.fields,
        runtime_categories=request.runtime_categories,
        include_context=request.include_context,
        model=request.model or DEFAULT_AGENT_LLM_MODEL,
        temperature=request.temperature if request.temperature is not None else DEFAULT_AGENT_LLM_TEMPERATURE,
        max_tokens=request.max_tokens if request.max_tokens is not None else DEFAULT_AGENT_MAX_TOKENS,
        max_concurrent=request.max_concurrent,
    )


# =============================================================================
# Endpoints
# =============================================================================


@router.post("/chat")
async def chat_completion(
    request: LLMChatRequest,
    current_user: Auth0User = Depends(get_current_user),
):
    """Chat completion endpoint."""
    return await llm_chat(request, current_user)


@router.post("/recommend")
async def recommend_completion(
    request: LLMRecommendRequest,
    current_user: Auth0User = Depends(get_current_user),
):
    """Recommendation completion endpoint."""
    return await llm_recommend(request, current_user)


@router.post("/autocomplete", response_model=AutocompleteResponse)
async def autocomplete_completion(
    request: AutocompleteRequest,
    current_user: Auth0User = Depends(get_current_user),
):
    """Autocomplete completion endpoint."""
    return await autocomplete_prompt(request, current_user)


@router.post("/run", response_model=OperationRunResponse)
async def run_completion(
    request: CompletionRequest,
    current_user: Auth0User = Depends(get_current_user),
) -> OperationRunResponse:
    """General batch completion (sync)."""
    return await run_sync_operation(request, current_user)


@router.post("/label", response_model=OperationRunResponse)
@router.post("/classify", response_model=OperationRunResponse)
async def label_completion(
    request: LabelRequest,
    current_user: Auth0User = Depends(get_current_user),
) -> OperationRunResponse:
    """Label completion (sync)."""
    return await run_sync_operation(_label_request_to_operation(request), current_user)


@router.post("/extract", response_model=OperationRunResponse)
async def extract_completion(
    request: ExtractRequest,
    current_user: Auth0User = Depends(get_current_user),
) -> OperationRunResponse:
    """Extract completion (sync)."""
    return await run_sync_operation(_extract_request_to_operation(request), current_user)


@router.post("/summarize", response_model=OperationRunResponse)
async def summarize_completion(
    request: SummarizeRequest,
    current_user: Auth0User = Depends(get_current_user),
) -> OperationRunResponse:
    """Summarize completion (sync)."""
    return await run_sync_operation(_summarize_request_to_operation(request), current_user)


@router.post("/enrich", response_model=OperationRunResponse)
async def enrich_completion(
    request: EnrichmentRequest,
    current_user: Auth0User = Depends(get_current_user),
) -> OperationRunResponse:
    """Enrich completion (sync)."""
    operation = _build_enrichment_operation(request)
    return await run_sync_operation(operation, current_user)
