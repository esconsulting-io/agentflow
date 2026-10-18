"""
Batch processing models.

Shared Pydantic models for batch operation requests and job management.
"""

import ipaddress
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from config.settings import (
    DEFAULT_AGENT_LLM_TEMPERATURE,
    DEFAULT_AGENT_MAX_TOKENS,
    DEFAULT_TOOL_LLM_MODEL,
)
from framework.knowledge.enrichment.models import CategoryMode, EnrichmentSchema, EnrichmentType
from framework.knowledge.sources.url_safety import UnsafeUrlError, is_public_ip, parse_http_url
from framework.llm.model_registry import ReasoningConfig
from framework.llm.response_formats import strict_json_schema
from framework.llm.task_executor import OperationConfig, OperationItem


def build_classification_response_format(categories: list[str] | None, *, multi_label: bool) -> dict[str, Any]:
    """Build a strict response_format for classification outputs."""
    if multi_label:
        item: dict[str, Any] = {"type": "string"}
        if categories:
            item["enum"] = categories
        return strict_json_schema(
            "multi_label_classification",
            {"labels": {"type": "array", "items": item}, "confidence": {"type": "number"}},
            ["labels", "confidence"],
        )

    label: dict[str, Any] = {"type": "string"}
    if categories:
        label["enum"] = categories
    return strict_json_schema(
        "single_label_classification",
        {"label": label, "confidence": {"type": "number"}},
        ["label", "confidence"],
    )


def build_classification_prompt(categories_str: str, *, multi_label: bool) -> str:
    """Build the system prompt for classification."""
    if multi_label:
        return (
            "You are a classification assistant. "
            f"Classify content into ALL applicable categories from this list: [{categories_str}]. "
            "Content often belongs to multiple categories - assign all that apply, not just the primary one. "
            "Return a json object with 'labels' (array of exact category names that apply) "
            "and 'confidence' (0-1 for overall classification)."
        )
    return (
        "You are a classification assistant. "
        f"Classify content into EXACTLY ONE of these categories: [{categories_str}]. "
        "Return a json object with 'label' (must be one of the exact category names) "
        "and 'confidence' (0-1)."
    )


def _enrichment_field_schema(field, runtime_categories: dict[str, list[str]] | None) -> dict[str, Any]:
    """Translate one ``EnrichmentField`` into a JSON Schema property.

    Thin adapter over `framework.knowledge.enrichment.processor._field_json_schema`
    — that module owns the canonical type-branch logic. The only difference
    is the input shape: the processor takes the per-field category list
    pre-resolved, this caller has the full ``{field_name: [...]}`` dict
    from the batch payload, so we resolve the lookup here and delegate.
    """
    from framework.knowledge.enrichment.processor import _field_json_schema

    return _field_json_schema(field, (runtime_categories or {}).get(field.name))


class OperationItemModel(BaseModel):
    """Incoming item payload."""

    model_config = ConfigDict(extra="allow")

    id: str | None = None
    content: str | None = Field(None, description="Primary text content for the model")
    metadata: dict[str, Any] | None = Field(default=None, description="Additional fields usable in prompt templates")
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
    """General-purpose completion request for completion and batch operations."""

    model_config = ConfigDict(extra="forbid")

    items: list[OperationItemModel]
    execution_mode: Literal["local", "provider_batch"] = Field(
        default="local",
        description="Use local concurrent completions or a discounted provider Batch API job.",
    )
    operation: str | None = Field(default=None, description="Optional semantic label")
    system_prompt: str | None = None
    user_prompt_template: str | None = None
    template: str | None = Field(default=None, description="Name of predefined template (e.g., 'email_category')")
    response_format: dict[str, Any] | None = None
    model: str | None = None
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=None, ge=1)
    reasoning: ReasoningConfig | None = None
    max_concurrent: int | None = Field(default=None, ge=1, le=100)

    # Classification-specific fields (baked-in prompts when provided)
    categories: list[str] | None = Field(
        default=None, description="Category names for classification. Triggers baked-in prompts."
    )
    multi_label: bool = Field(default=False, description="If true, allow multiple labels per item.")

    # Summarization-specific fields
    summary_instructions: str | None = Field(
        default=None, description="Instructions for summarization. Triggers baked-in prompts."
    )

    # Extraction-specific fields
    extraction_instructions: str | None = Field(
        default=None, description="Instructions for extraction. Triggers baked-in prompts."
    )

    # Enrichment-specific fields
    fields: list[dict[str, Any]] | None = Field(default=None, description="Field definitions for enrichment.")
    runtime_categories: dict[str, list[str]] | None = None
    include_context: bool | None = None

    # Async batch completion callback
    webhook_url: str | None = Field(default=None, description="Optional URL called when an async batch finishes.")
    webhook_secret: str | None = Field(default=None, description="Optional HMAC secret for webhook signatures.")

    @field_validator("items")
    @classmethod
    def ensure_items(cls, value: list[OperationItemModel]) -> list[OperationItemModel]:
        if not value:
            raise ValueError("items must not be empty")
        return value

    @field_validator("operation")
    @classmethod
    def normalize_operation(cls, value: str | None) -> str | None:
        if value == "classify":
            return "label"
        return value

    @field_validator("webhook_url")
    @classmethod
    def validate_webhook_url(cls, value: str | None) -> str | None:
        """Reject webhook URLs whose host is an IP literal pointing at non-public space.

        Hostname-based URLs are checked again at delivery time
        (`assert_url_fetch_allowed`) which performs DNS resolution and
        re-applies the same `is_public_ip` predicate.
        """
        if value is None:
            return None
        try:
            parsed = parse_http_url(value)
        except UnsafeUrlError as exc:
            raise ValueError(str(exc)) from exc
        hostname = parsed.hostname or ""
        try:
            ipaddress.ip_address(hostname)
        except ValueError:
            return parsed.geturl()
        if not is_public_ip(hostname):
            raise ValueError("webhook_url host must be public")
        return parsed.geturl()

    def _build_baked_prompts(self) -> tuple[str | None, str | None, dict[str, Any] | None]:
        """Build system prompt, user template, and response format from baked-in logic."""
        system_prompt = self.system_prompt
        user_template = self.user_prompt_template
        response_format = self.response_format

        # Classification: triggers either when an explicit category list is
        # given (typed batch API) or when the caller signals a label-style
        # operation. API AI enrichment also maps `category`, `purpose`, and
        # `severity` here.
        # Each default below is applied independently rather than gated on
        # `not system_prompt`. A custom `system_prompt` shouldn't quietly
        # drop the JSON `response_format` default — losing the structured
        # output guarantee silently was the bug behind the previous gating.
        is_label_operation = self.operation in {"label", "category", "purpose", "severity"}
        if (self.categories or is_label_operation) and not self.template:
            if not system_prompt:
                if self.categories:
                    categories_str = ", ".join(self.categories)
                    system_prompt = build_classification_prompt(categories_str, multi_label=self.multi_label)
                else:
                    # `operation="label"` without `categories`: free-form classifier.
                    system_prompt = (
                        "You are a classification assistant. Analyze the provided content and return a label. "
                        "Return a json object with 'label' and 'confidence' keys."
                    )
            if not user_template:
                user_template = "Classify this content:\n\n{content}"
            if not response_format:
                response_format = (
                    build_classification_response_format(self.categories, multi_label=self.multi_label)
                    if self.categories
                    else {"type": "json_object"}
                )

        # Summarization with instructions. Each default below is applied
        # independently rather than gated on `not system_prompt`. A custom
        # `system_prompt` shouldn't silently drop the `user_template` default
        # that injects the caller's `summary_instructions` into the prompt —
        # same gating bug the label/extraction/enrichment blocks had.
        if self.summary_instructions and not self.template:
            if not system_prompt:
                system_prompt = "You are a concise summarization assistant."
            if not user_template:
                user_template = (
                    f"{{content}}\n\nInstructions:\n{self.summary_instructions}\n"
                    "Return the summary as short paragraphs."
                )

        # Extraction with instructions. Each default below is applied
        # independently rather than gated on `not system_prompt`. A custom
        # `system_prompt` shouldn't quietly drop the JSON `response_format`
        # default — same gating bug the label and enrichment blocks had.
        if self.extraction_instructions and not self.template:
            if not system_prompt:
                system_prompt = (
                    "You are a precise information extraction assistant. "
                    "Return only valid JSON that matches the requested format."
                )
            if not user_template:
                user_template = f"{{content}}\n\nFollow these instructions:\n{self.extraction_instructions}"
            if not response_format:
                response_format = {"type": "json_object"}

        # Enrichment with field definitions. Each default below is applied
        # independently rather than gated on `not system_prompt`. A custom
        # `system_prompt` shouldn't quietly drop the strict JSON schema
        # `response_format` default — same gating bug the label block had.
        if self.fields and not self.template:
            schema = EnrichmentSchema.from_dict(
                {
                    "fields": self.fields,
                    "model": self.model or DEFAULT_TOOL_LLM_MODEL,
                    "temperature": (
                        self.temperature if self.temperature is not None else DEFAULT_AGENT_LLM_TEMPERATURE
                    ),
                    "max_tokens": min(self.max_tokens or DEFAULT_AGENT_MAX_TOKENS, 4096),
                }
            )
            if not system_prompt:
                system_prompt = "You are a metadata extraction assistant. Return ONLY JSON matching the schema."
            if not user_template:
                field_instructions = []
                for field in schema.fields:
                    parts = [f"- {field.name} ({field.type.value})"]
                    if field.prompt:
                        parts.append(f": {field.prompt}")
                    if field.type == EnrichmentType.CATEGORY:
                        categories = (self.runtime_categories or {}).get(field.name) or field.categories or []
                        if categories:
                            parts.append(f" [choose from: {', '.join(categories)}]")
                        if field.category_mode == CategoryMode.MULTI:
                            parts.append(" (multi-select)")
                    field_instructions.append("".join(parts))
                context_hint = "\nRelevant metadata is available in the prompt fields." if self.include_context else ""
                user_template = "{content}\n\nFields to extract:\n" + "\n".join(field_instructions) + context_hint
            if not response_format:
                response_format = strict_json_schema(
                    "enrichment_extraction",
                    {field.name: _enrichment_field_schema(field, self.runtime_categories) for field in schema.fields},
                    [field.name for field in schema.fields],
                )

        if self.operation == "sentiment" and not self.template:
            if not system_prompt:
                system_prompt = (
                    "You are a sentiment analysis assistant. Return only JSON with a sentiment label, "
                    "a numeric score from -1 to 1, and confidence from 0 to 1."
                )
            if not user_template:
                user_template = "Analyze the sentiment of this content:\n\n{content}"
            if not response_format:
                response_format = strict_json_schema(
                    "sentiment_score",
                    {
                        "sentiment": {"type": "string", "enum": ["negative", "neutral", "positive"]},
                        "score": {"type": "number"},
                        "confidence": {"type": "number"},
                    },
                    ["sentiment", "score", "confidence"],
                )

        if self.operation == "boolean" and not self.template:
            if not system_prompt:
                system_prompt = "You are a precise boolean classifier. Return only JSON."
            if not user_template:
                user_template = "{content}\n\nAnswer the requested question as true or false."
            if not response_format:
                response_format = strict_json_schema(
                    "boolean_classification",
                    {"value": {"type": "boolean"}, "confidence": {"type": "number"}},
                    ["value", "confidence"],
                )

        if self.operation == "numeric" and not self.template:
            if not system_prompt:
                system_prompt = "You are a precise numeric extraction assistant. Return only JSON."
            if not user_template:
                user_template = "{content}\n\nExtract the requested numeric value."
            if not response_format:
                response_format = strict_json_schema(
                    "numeric_extraction",
                    {"value": {"type": "number"}, "confidence": {"type": "number"}},
                    ["value", "confidence"],
                )

        return system_prompt, user_template, response_format

    def to_config(self) -> OperationConfig:
        system_prompt, user_template, response_format = self._build_baked_prompts()

        return OperationConfig(
            operation=self.operation,
            system_prompt=system_prompt,
            user_prompt_template=user_template,
            template_name=self.template,
            response_format=response_format,
            model=self.model or DEFAULT_TOOL_LLM_MODEL,
            temperature=(self.temperature if self.temperature is not None else DEFAULT_AGENT_LLM_TEMPERATURE),
            max_tokens=self.max_tokens or DEFAULT_AGENT_MAX_TOKENS,
            reasoning=self.reasoning,
            items=[item.to_operation_item() for item in self.items],
        )

    def serialized_items(self) -> list[dict[str, Any]]:
        return [item.serialized() for item in self.items]

    def serialized_config(self) -> dict[str, Any]:
        """Subset saved alongside the job for debugging.

        ``webhook_secret`` is included intentionally — the batch worker
        reads it back through ``_attach_request_payload`` to reconstruct
        the request and sign the outgoing webhook with HMAC. The secret
        must never reach API clients: every read path that returns
        ``metadata`` to a client goes through ``_public_metadata`` in
        ``app/endpoints/batches.py``, which redacts ``webhook_secret``
        from both the top-level metadata and the nested ``config`` dict.
        """
        return self.model_dump(exclude={"items"})


class JobStatusResponse(BaseModel):
    """Response model for batch job status."""

    id: str = Field(..., description="Unique job identifier")
    status: str = Field(..., description="Job status: queued, processing, submitted, completed, failed, cancelled")
    progress: dict[str, Any] = Field(..., description="Progress information with processed/total/percent")
    created_by_user_id: str | None = Field(None, description="User who created the job")
    created_at: str | None = Field(None, description="ISO timestamp when job was created")
    started_at: str | None = Field(None, description="ISO timestamp when processing started")
    completed_at: str | None = Field(None, description="ISO timestamp when job completed")
    error: str | None = Field(None, description="Error message if job failed")
    failed_items: int | None = Field(None, ge=0, description="Failed file checkpoints for knowledge-base ingestion")
    empty_items: int | None = Field(None, ge=0, description="KB ingestion files with no extractable chunks")
    indexed_items: int | None = Field(None, ge=0, description="KB ingestion files with searchable chunks")
    metadata: dict[str, Any] | None = Field(None, description="Job metadata and configuration")


class JobResultsResponse(BaseModel):
    """Response model for batch job results."""

    id: str = Field(..., description="Unique job identifier")
    status: str = Field(..., description="Job status")
    offset: int = Field(..., description="Result offset for pagination")
    limit: int = Field(..., description="Maximum results returned")
    total: int = Field(..., description="Total results available")
    has_more: bool = Field(..., description="Whether more results are available after this page")
    next_offset: int | None = Field(None, description="Offset to request the next page")
    results: list[dict[str, Any]] = Field(..., description="Job results")


class OperationJobResponse(BaseModel):
    """Response model when submitting a batch job."""

    id: str = Field(..., description="Unique job identifier")
    status: str = Field(default="queued", description="Initial job status")
    total_items: int = Field(..., description="Total number of items to process")


class JobListResponse(BaseModel):
    """Response model for listing batch jobs."""

    jobs: list[JobStatusResponse]
    total: int
    offset: int
    limit: int
    has_more: bool
    next_offset: int | None = None


__all__ = [
    "CompletionRequest",
    "JobStatusResponse",
    "JobListResponse",
    "JobResultsResponse",
    "OperationJobResponse",
    "OperationItemModel",
    "build_classification_response_format",
    "build_classification_prompt",
]
