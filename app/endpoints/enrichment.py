"""
Enrichment API Endpoints

Provides structured metadata extraction from arbitrary content using LLM.
"""

from typing import Any

from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel, Field
from framework.middleware.auth0_middleware import Auth0User, get_current_user

from framework.knowledge.enrichment import EnrichmentProcessor, EnrichmentSchema
from framework.logging.enhanced_logger import get_logger

# Router with authentication required for all routes
router = APIRouter(
    prefix="/api/enrichment",
    tags=["enrichment"],
    dependencies=[Depends(get_current_user)]
)
logger = get_logger()


class EnrichmentRequest(BaseModel):
    """
    Request model for content enrichment.

    This model defines what content to enrich and what metadata fields to extract.
    """

    # Content to enrich
    content: str = Field(
        ...,
        min_length=1,
        max_length=100000,
        description="Text content to analyze and extract metadata from",
    )

    # Schema definition (list of field configurations)
    fields: list[dict[str, Any]] = Field(
        ...,
        min_length=1,
        description=(
            "List of fields to extract. Each field must have 'name' and 'type'. "
            "See EnrichmentField schema for full options."
        ),
    )

    # Runtime overrides
    runtime_categories: dict[str, list[str]] | None = Field(
        None,
        description="Override predefined categories at runtime (field_name -> categories list)",
    )

    context: dict[str, Any] | None = Field(
        None, description="Additional context to aid extraction (e.g., sender, subject, filename)"
    )

    # LLM configuration overrides
    model: str | None = Field(
        None, description="Override default LLM model for this request"
    )
    temperature: float | None = Field(
        None, ge=0.0, le=2.0, description="Override default temperature"
    )
    max_tokens: int | None = Field(
        None, ge=64, le=4096, description="Override default max tokens"
    )
    include_context: bool | None = Field(
        None, description="Whether to include context in extraction prompt"
    )


class EnrichmentResponse(BaseModel):
    """Response from enrichment operation."""

    metadata: dict[str, Any] = Field(description="Extracted metadata fields")
    model_used: str = Field(description="LLM model used for extraction")
    processing_time_ms: float = Field(description="Processing time in milliseconds")
    success: bool = Field(description="Whether enrichment succeeded")
    warnings: list[str] = Field(
        default_factory=list, description="Warnings during processing"
    )
    failed_fields: list[str] = Field(
        default_factory=list, description="Fields that failed to extract"
    )


@router.post(
    "/enrich",
    summary="Enrich Content with Structured Metadata",
    description=(
        "Extract structured metadata from arbitrary text content using LLM. "
        "Supports categorization, sentiment analysis, summarization, and custom extraction."
    ),
    response_model=EnrichmentResponse,
    responses={
        200: {
            "description": "Enrichment completed successfully",
            "content": {
                "application/json": {
                    "example": {
                        "metadata": {
                            "category": "Sales",
                            "sentiment": "positive",
                            "urgency": "High",
                            "has_deadline": True,
                        },
                        "model_used": "openai/gpt-4o-mini",
                        "processing_time_ms": 234.5,
                        "success": True,
                        "warnings": [],
                        "failed_fields": [],
                    }
                }
            },
        },
        400: {"description": "Invalid request parameters"},
        422: {"description": "Validation error in request data"},
        500: {"description": "Internal server error during enrichment"},
    },
)
async def enrich_content(request: EnrichmentRequest) -> EnrichmentResponse:
    """
    Extract structured metadata from content.

    This endpoint uses LLM to analyze content and extract specific metadata fields
    based on a provided schema. It's designed for:

    - **Email categorization**: Classify emails into departments, urgency levels
    - **Meeting enrichment**: Extract topics, action items, sentiment
    - **Document analysis**: Summarize, categorize, extract key information
    - **Custom extraction**: Define any fields you need extracted

    The LLM is instructed to return valid JSON matching your schema, with automatic
    validation and normalization of the results.

    ## Examples

    ### Email Categorization
    ```json
    {
      "content": "Hi, I need help with my account login...",
      "fields": [
        {
          "name": "category",
          "type": "category",
          "categories": ["Sales", "Support", "Marketing"],
          "category_mode": "single"
        },
        {
          "name": "urgency",
          "type": "category",
          "categories": ["Critical", "High", "Normal", "Low"],
          "category_mode": "single"
        },
        {
          "name": "sentiment",
          "type": "sentiment"
        }
      ]
    }
    ```

    ### Meeting Analysis
    ```json
    {
      "content": "We discussed Q4 roadmap and engineering timelines...",
      "fields": [
        {
          "name": "topics",
          "type": "category",
          "categories": ["Product", "Engineering", "Sales", "HR"],
          "category_mode": "multi"
        },
        {
          "name": "summary",
          "type": "summary"
        },
        {
          "name": "has_action_items",
          "type": "boolean",
          "prompt": "Are there any action items or follow-ups mentioned?"
        }
      ]
    }
    ```

    ### Custom Extraction
    ```json
    {
      "content": "Project deadline is March 15th. Budget approved at $50k.",
      "fields": [
        {
          "name": "deadline_mentioned",
          "type": "boolean",
          "prompt": "Is a deadline or due date mentioned?"
        },
        {
          "name": "budget_info",
          "type": "extraction",
          "prompt": "Extract any budget or financial information mentioned"
        }
      ]
    }
    ```

    ### Runtime Categories
    ```json
    {
      "content": "Server is down, urgent fix needed!",
      "fields": [
        {
          "name": "priority",
          "type": "category",
          "category_mode": "single"
        }
      ],
      "runtime_categories": {
        "priority": ["P0", "P1", "P2", "P3"]
      }
    }
    ```
    """
    # Build schema from request
    schema_dict = {"fields": request.fields}
    
    # Add overrides (only if provided)
    for key in ["model", "temperature", "max_tokens", "include_context"]:
        if (val := getattr(request, key, None)) is not None:
            schema_dict[key] = val

    schema = EnrichmentSchema.from_dict(schema_dict)

    # Enrich and return
    result = await EnrichmentProcessor(schema).enrich(
        content=request.content.strip(),
        runtime_categories=request.runtime_categories,
        context=request.context,
    )
    
    return EnrichmentResponse(**result)


@router.get(
    "/health",
    summary="Enrichment Service Health Check",
    description="Check if enrichment service is ready and LLM service is available",
)
async def enrichment_health() -> dict[str, Any]:
    """Health check for enrichment service."""
    from config.settings import DEFAULT_ENRICHMENT_LLM_CONFIG
    from framework.services import ServiceRegistry

    # Check if LLM service is available
    try:
        ServiceRegistry.get("llm_service")
        llm_available = True
    except ValueError:
        llm_available = False

    return {
        "status": "healthy" if llm_available else "degraded",
        "llm_service_available": llm_available,
        "default_model": DEFAULT_ENRICHMENT_LLM_CONFIG["model"],
        "default_temperature": DEFAULT_ENRICHMENT_LLM_CONFIG["temperature"],
        "default_max_tokens": DEFAULT_ENRICHMENT_LLM_CONFIG["max_tokens"],
    }

