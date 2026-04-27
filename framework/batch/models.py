"""
Batch processing models.

Shared Pydantic models for batch operation requests and job management.
"""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from config.settings import DEFAULT_AGENT_LLM_MODEL, DEFAULT_AGENT_LLM_TEMPERATURE, DEFAULT_AGENT_MAX_TOKENS
from framework.llm.response_formats import strict_json_schema
from framework.llm.task_executor import OperationConfig, OperationItem

_MULTI_LABEL_SCHEMA = strict_json_schema(
    "multi_label_classification",
    {"labels": {"type": "array", "items": {"type": "string"}}, "confidence": {"type": "number"}},
    ["labels", "confidence"],
)
_SINGLE_LABEL_SCHEMA = strict_json_schema(
    "single_label_classification",
    {"label": {"type": "string"}, "confidence": {"type": "number"}},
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

    items: list[OperationItemModel]
    operation: str | None = Field(default=None, description="Optional semantic label")
    system_prompt: str | None = None
    user_prompt_template: str | None = None
    template: str | None = Field(default=None, description="Name of predefined template (e.g., 'email_category')")
    response_format: dict[str, Any] | None = None
    model: str | None = None
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=None, ge=1)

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
            system_prompt = build_classification_prompt(categories_str, multi_label=self.multi_label)
            if not response_format:
                response_format = _MULTI_LABEL_SCHEMA if self.multi_label else _SINGLE_LABEL_SCHEMA
            if not user_template:
                user_template = "Classify this content:\n\n{content}"

        # Summarization with instructions
        if self.summary_instructions and not system_prompt:
            system_prompt = "You are a concise summarization assistant."
            if not user_template:
                user_template = (
                    f"{{content}}\n\nInstructions:\n{self.summary_instructions}\n"
                    "Return the summary as short paragraphs."
                )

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
            temperature=(self.temperature if self.temperature is not None else DEFAULT_AGENT_LLM_TEMPERATURE),
            max_tokens=self.max_tokens or DEFAULT_AGENT_MAX_TOKENS,
            items=[item.to_operation_item() for item in self.items],
        )

    def serialized_items(self) -> list[dict[str, Any]]:
        return [item.serialized() for item in self.items]

    def serialized_config(self) -> dict[str, Any]:
        """Subset saved alongside the job for debugging."""
        return self.model_dump(exclude={"items"})


class JobStatusResponse(BaseModel):
    """Response model for batch job status."""

    id: str = Field(..., description="Unique job identifier")
    status: str = Field(..., description="Job status: queued, processing, completed, failed, cancelled")
    progress: dict[str, Any] = Field(..., description="Progress information with processed/total/percent")
    created_by_user_id: str | None = Field(None, description="User who created the job")
    created_at: str | None = Field(None, description="ISO timestamp when job was created")
    started_at: str | None = Field(None, description="ISO timestamp when processing started")
    completed_at: str | None = Field(None, description="ISO timestamp when job completed")
    error: str | None = Field(None, description="Error message if job failed")
    metadata: dict[str, Any] | None = Field(None, description="Job metadata and configuration")


class JobResultsResponse(BaseModel):
    """Response model for batch job results."""

    id: str = Field(..., description="Unique job identifier")
    status: str = Field(..., description="Job status")
    offset: int = Field(..., description="Result offset for pagination")
    limit: int = Field(..., description="Maximum results returned")
    results: list[dict[str, Any]] = Field(..., description="Job results")


class OperationJobResponse(BaseModel):
    """Response model when submitting a batch job."""

    id: str = Field(..., description="Unique job identifier")
    status: str = Field(default="queued", description="Initial job status")
    total_items: int = Field(..., description="Total number of items to process")


__all__ = [
    "CompletionRequest",
    "JobStatusResponse",
    "JobResultsResponse",
    "OperationJobResponse",
    "OperationItemModel",
    "build_classification_prompt",
]
