"""
LLM completion endpoints

Provides synchronous completion endpoints under /api/completions/.
For async/batch processing, use /api/batches.
"""
from __future__ import annotations

import json
import uuid
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel, Field, ConfigDict, field_validator

from config.settings import (
    DEFAULT_AGENT_LLM_MODEL,
    DEFAULT_AGENT_LLM_TEMPERATURE,
    DEFAULT_AGENT_MAX_TOKENS,
)
from framework.batch.job_store import JobMetadata, create_job
from framework.batch.models import OperationJobResponse
from framework.batch.processor import process_batch_job
from framework.knowledge.enrichment import EnrichmentSchema
from framework.llm.task_executor import OperationConfig, OperationItem, execute_operation
from framework.logging.enhanced_logger import get_logger
from framework.middleware.auth0_middleware import Auth0User, get_current_user

# Import chat-related models and functions from llm.py
from .llm import (
    LLMChatRequest,
    LLMRecommendRequest,
    AutocompleteRequest,
    AutocompleteResponse,
    llm_chat,
    llm_recommend,
    autocomplete_prompt,
)

router = APIRouter(
    prefix="/api/completions",
    tags=["completions"],
    dependencies=[Depends(get_current_user)],
)
logger = get_logger()

# Constants
MAX_SYNC_ITEMS = 50
MAX_RESULTS_LIMIT = 10_000


# =============================================================================
# Shared Models and Helpers
# =============================================================================

class OperationItemModel(BaseModel):
    """Incoming item payload."""

    model_config = ConfigDict(extra="allow")

    id: str | None = None
    content: str | None = Field(None, description="Primary text content for the model")
    metadata: dict[str, Any] | None = Field(
        default=None, description="Additional fields usable in prompt templates"
    )
    messages: list[dict[str, Any]] | None = Field(
        default=None, description="Explicit message list overriding prompt templates"
    )

    def to_operation_item(self) -> OperationItem:
        payload: dict[str, Any] = {}
        if self.metadata:
            payload.update(self.metadata)
        extras = getattr(self, "model_extra", None)
        if extras:
            payload.update(extras)
        if self.content is not None:
            payload.setdefault("content", self.content)
        return OperationItem(id=self.id, payload=payload, messages=self.messages)

    def serialized(self) -> dict[str, Any]:
        return self.model_dump()


class CompletionRequest(BaseModel):
    """General-purpose completion request for /api/completions/* endpoints."""

    items: list[OperationItemModel]
    operation: str | None = Field(default=None, description="Optional semantic label")
    system_prompt: str | None = None
    user_prompt_template: str | None = None
    template: str | None = Field(
        default=None, description="Name of predefined template (e.g., 'email_category')"
    )
    response_format: dict[str, Any] | None = None
    model: str | None = None
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=None, ge=1)
    
    # Classification-specific fields (baked-in prompts when provided)
    categories: list[str] | None = Field(
        default=None, 
        description="Category names for classification. Triggers baked-in prompts."
    )
    multi_label: bool = Field(
        default=False,
        description="If true, allow multiple labels per item."
    )
    
    # Summarization-specific fields
    summary_instructions: str | None = Field(
        default=None,
        description="Instructions for summarization. Triggers baked-in prompts."
    )
    
    # Extraction-specific fields
    extraction_instructions: str | None = Field(
        default=None,
        description="Instructions for extraction. Triggers baked-in prompts."
    )

    @field_validator("items")
    @classmethod
    def ensure_items(cls, value: list[OperationItemModel]) -> list[OperationItemModel]:
        if not value:
            raise ValueError("items must not be empty")
        return value

    def _build_baked_prompts(self) -> tuple[str | None, str | None, dict[str, Any] | None]:
        """Build system prompt, user template, and response format from baked-in logic."""
        system_prompt = self.system_prompt
        user_template = self.user_prompt_template
        response_format = self.response_format
        
        # Classification with categories
        if self.categories and not system_prompt:
            categories_str = ", ".join(self.categories)
            if self.multi_label:
                system_prompt = (
                    f"You are a classification assistant. Classify content into ALL applicable categories from this list: [{categories_str}]. "
                    f"Content often belongs to multiple categories - assign all that apply, not just the primary one. "
                    f"Return a json object with 'labels' (array of exact category names that apply) and 'confidence' (0-1 for overall classification)."
                )
            else:
                system_prompt = (
                    f"You are a classification assistant. Classify content into EXACTLY ONE of these categories: [{categories_str}]. "
                    f"Return a json object with 'label' (must be one of the exact category names) and 'confidence' (0-1)."
                )
            if not user_template:
                user_template = "Classify this content:\n\n{content}"
            if not response_format:
                response_format = {"type": "json_object"}
        
        # Summarization with instructions
        if self.summary_instructions and not system_prompt:
            system_prompt = "You are a concise summarization assistant."
            if not user_template:
                user_template = f"{{content}}\n\nInstructions:\n{self.summary_instructions}\nReturn the summary as short paragraphs."
        
        # Extraction with instructions
        if self.extraction_instructions and not system_prompt:
            system_prompt = (
                "You are a precise information extraction assistant. "
                "Return only valid JSON that matches the requested format."
            )
            if not user_template:
                user_template = f"{{content}}\n\nFollow these instructions:\n{self.extraction_instructions}"
            if not response_format:
                response_format = {"type": "json_object"}
        
        return system_prompt, user_template, response_format

    def to_config(self) -> OperationConfig:
        system_prompt, user_template, response_format = self._build_baked_prompts()
        
        return OperationConfig(
            operation=self.operation,
            system_prompt=system_prompt,
            user_prompt_template=user_template,
            template_name=self.template,
            response_format=response_format,
            model=self.model or DEFAULT_AGENT_LLM_MODEL,
            temperature=(
                self.temperature
                if self.temperature is not None
                else DEFAULT_AGENT_LLM_TEMPERATURE
            ),
            max_tokens=self.max_tokens or DEFAULT_AGENT_MAX_TOKENS,
            items=[item.to_operation_item() for item in self.items],
        )

    def serialized_items(self) -> list[dict[str, Any]]:
        return [item.serialized() for item in self.items]

    def serialized_config(self) -> dict[str, Any]:
        """Subset saved alongside the job for debugging."""
        return self.model_dump(exclude={"items"})


class OperationRunResponse(BaseModel):
    results: list[dict[str, Any]]
    model: str


def _tenant_id(user: Auth0User) -> str | None:
    return str(user.tenant_id) if getattr(user, "tenant_id", None) else None


def _user_id(user: Auth0User) -> str | None:
    return str(user.user_id) if getattr(user, "user_id", None) else None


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
    results = await execute_operation(config, tenant_id=_tenant_id(current_user))

    return OperationRunResponse(results=results, model=config.model or DEFAULT_AGENT_LLM_MODEL)


async def _submit_async_request(
    request: CompletionRequest,
    background_tasks: BackgroundTasks,
    current_user: Auth0User,
) -> OperationJobResponse:
    job_id = str(uuid.uuid4())
    items_serialized = request.serialized_items()
    metadata = JobMetadata(
        operation=request.operation,
        config=request.serialized_config(),
    )

    await create_job(
        job_id=job_id,
        tenant_id=_tenant_id(current_user),
        user_id=_user_id(current_user),
        items=items_serialized,
        metadata=metadata,
    )

    payload_dict = request.model_dump()
    tenant = _tenant_id(current_user)

    background_tasks.add_task(process_batch_job, job_id, payload_dict, tenant)

    return OperationJobResponse(job_id=job_id, total_items=len(request.items))


# Expose helpers for other modules (batches.py, files.py)
run_sync_operation = _execute_sync_request
submit_async_operation = _submit_async_request


# =============================================================================
# Task-Specific Models and Converters
# =============================================================================

class LabelRequest(BaseModel):
    items: list[OperationItemModel]
    categories: list[str] | None = Field(
        default=None, 
        description="List of valid category names. Model will be constrained to these."
    )
    multi_label: bool = Field(
        default=False,
        description="If true, allow multiple labels per item."
    )
    template: str | None = Field(
        default=None, description="Name from LABELING_TEMPLATES (e.g., 'email_category')"
    )
    system_prompt: str | None = Field(
        default=None, description="Override default system prompt (advanced)"
    )
    user_prompt_template: str | None = Field(
        default=None, description="Override default user prompt (advanced)"
    )
    response_format: dict[str, Any] | None = None
    model: str | None = None
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=None, ge=1)


def _label_request_to_operation(request: LabelRequest) -> CompletionRequest:
    # Use explicit prompts if provided, otherwise use baked-in defaults
    system_prompt = request.system_prompt
    user_prompt_template = request.user_prompt_template
    response_format = request.response_format or {"type": "json_object"}

    # Build default prompts if not overridden
    if not request.template and not system_prompt:
        if request.categories:
            categories_str = ", ".join(request.categories)
            if request.multi_label:
                system_prompt = (
                    f"You are a classification assistant. Classify content into ALL applicable categories from this list: [{categories_str}]. "
                    f"Content often belongs to multiple categories - assign all that apply, not just the primary one. "
                    f"Return a json object with 'labels' (array of exact category names that apply) and 'confidence' (0-1 for overall classification)."
                )
            else:
                system_prompt = (
                    f"You are a classification assistant. Classify content into EXACTLY ONE of these categories: [{categories_str}]. "
                    f"Return a json object with 'label' (must be one of the exact category names) and 'confidence' (0-1)."
                )
        else:
            system_prompt = (
                "You are a classification assistant. Analyze the provided content and return a label. "
                "Return a json object with 'label' and 'confidence' keys."
            )

    if not request.template and not user_prompt_template:
        user_prompt_template = "Classify this content:\n\n{content}"

    return CompletionRequest(
        operation="label",
        items=request.items,
        template=request.template,
        system_prompt=system_prompt,
        user_prompt_template=user_prompt_template,
        response_format=response_format,
        model=request.model or DEFAULT_AGENT_LLM_MODEL,
        temperature=request.temperature or DEFAULT_AGENT_LLM_TEMPERATURE,
        max_tokens=request.max_tokens or DEFAULT_AGENT_MAX_TOKENS,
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


def _summarize_request_to_operation(request: SummarizeRequest) -> CompletionRequest:
    system_prompt = "You are a concise summarization assistant."
    user_template = (
        "{content}\n\nInstructions:\n"
        f"{request.summary_instructions}\n"
        "Return the summary as short paragraphs."
    )
    return CompletionRequest(
        operation="summarize",
        items=request.items,
        system_prompt=system_prompt,
        user_prompt_template=user_template,
        response_format=request.response_format,
        model=request.model or DEFAULT_AGENT_LLM_MODEL,
        temperature=request.temperature or DEFAULT_AGENT_LLM_TEMPERATURE,
        max_tokens=request.max_tokens or DEFAULT_AGENT_MAX_TOKENS,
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


def _extract_request_to_operation(request: ExtractRequest) -> CompletionRequest:
    system_prompt = (
        "You are a precise information extraction assistant. "
        "Return only valid JSON that matches the requested format."
    )
    user_template = (
        "{content}\n\n"
        "Follow these instructions:\n"
        f"{request.extraction_instructions}"
    )
    return CompletionRequest(
        operation="extract",
        items=request.items,
        system_prompt=system_prompt,
        user_prompt_template=user_template,
        response_format=request.response_format,
        model=request.model or DEFAULT_AGENT_LLM_MODEL,
        temperature=request.temperature or 0.0,
        max_tokens=request.max_tokens or DEFAULT_AGENT_MAX_TOKENS,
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


def _build_enrichment_operation(request: EnrichmentRequest) -> CompletionRequest:
    schema_dict = {
        "fields": request.fields,
        "model": request.model or DEFAULT_AGENT_LLM_MODEL,
        "temperature": request.temperature or DEFAULT_AGENT_LLM_TEMPERATURE,
        "max_tokens": request.max_tokens or DEFAULT_AGENT_MAX_TOKENS,
        "include_context": request.include_context,
    }
    schema = EnrichmentSchema.from_dict(schema_dict)
    schema.include_context = request.include_context if request.include_context is not None else schema.include_context

    # Build prompts from schema
    field_instructions = []
    for field in schema.fields:
        entry = field.model_dump()
        field_instructions.append(json.dumps(entry))
    instructions = "\n".join(field_instructions)

    system_prompt = "You are a metadata extraction assistant. Return ONLY JSON matching the schema."
    user_template = (
        "{content}\n\n"
        "Fields to extract (JSON definitions per line):\n"
        f"{instructions}\n"
        "Include relevant values from metadata when helpful."
    )

    if request.runtime_categories:
        user_template += (
            "\nRuntime category overrides (JSON):\n"
            f"{json.dumps(request.runtime_categories)}"
        )

    return CompletionRequest(
        operation="enrich",
        items=request.items,
        system_prompt=system_prompt,
        user_prompt_template=user_template,
        response_format={"type": "json_object"},
        model=schema.model,
        temperature=schema.temperature,
        max_tokens=schema.max_tokens,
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


