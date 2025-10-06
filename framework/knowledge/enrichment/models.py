"""
Enrichment Schema Models

Defines the schema and configuration for structured metadata extraction
from documents, emails, meetings, and other content.
"""

from enum import Enum
from typing import Any

from pydantic import BaseModel, Field, field_validator


class EnrichmentType(str, Enum):
    """Types of enrichment operations."""

    CATEGORY = "category"  # Classification into predefined categories
    SUMMARY = "summary"  # Generate concise summary
    SENTIMENT = "sentiment"  # Analyze sentiment (positive/negative/neutral)
    EXTRACTION = "extraction"  # Extract specific information
    BOOLEAN = "boolean"  # Yes/no question


class CategoryMode(str, Enum):
    """How categories are selected."""

    SINGLE = "single"  # Mutually exclusive (one category only)
    MULTI = "multi"  # Multiple selections allowed


class EnrichmentField(BaseModel):
    """
    Defines a single enrichment field to extract.

    This model specifies what metadata to extract, how to extract it,
    and validation rules for the extracted data.
    """

    # Core field definition
    name: str = Field(description="Field name in output metadata (use snake_case)")
    type: EnrichmentType = Field(description="Type of enrichment operation")

    # For CATEGORY type
    categories: list[str] | None = Field(
        None, description="Predefined categories (can be overridden at runtime)"
    )
    category_mode: CategoryMode = Field(
        default=CategoryMode.SINGLE, description="Single or multi-select for categories"
    )

    # For EXTRACTION and BOOLEAN types
    prompt: str | None = Field(None, description="Question or instruction for extraction")

    # Field configuration
    required: bool = Field(default=True, description="Whether field is required in output")


class EnrichmentSchema(BaseModel):
    """
    Complete schema defining what metadata to extract from content.

    This schema is used to configure the EnrichmentProcessor with
    specific fields, categories, and extraction instructions.
    """

    fields: list[EnrichmentField] = Field(
        min_length=1, description="Fields to extract (must have at least one)"
    )

    # LLM configuration
    model: str = Field(
        default="openai/gpt-4o-mini", description="LLM model to use for extraction"
    )
    temperature: float = Field(
        default=0.0, ge=0.0, le=2.0, description="LLM temperature (0.0 = deterministic)"
    )
    max_tokens: int = Field(
        default=1024, ge=64, le=4096, description="Maximum tokens in LLM response"
    )

    # Context configuration
    include_context: bool = Field(default=False)
    max_content_length: int = Field(default=4000, ge=100)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | list[dict[str, Any]]) -> "EnrichmentSchema":
        """Create schema from dict or list of field dicts."""
        if isinstance(data, list):
            return cls(fields=[EnrichmentField(**field) for field in data])
        return cls(**data)


__all__ = [
    "EnrichmentType",
    "CategoryMode",
    "EnrichmentField",
    "EnrichmentSchema",
]

