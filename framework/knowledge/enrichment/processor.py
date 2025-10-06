"""
Enrichment Processor

Handles LLM-based metadata extraction with guaranteed JSON output.
"""

import json
import time
from typing import Any

from framework.knowledge.enrichment.models import (
    CategoryMode,
    EnrichmentField,
    EnrichmentSchema,
    EnrichmentType,
)
from framework.logging.enhanced_logger import get_logger
from framework.services import ServiceRegistry

logger = get_logger()


class EnrichmentProcessor:
    """
    Processes content to extract structured metadata using LLM.

    Uses response_format to guarantee valid JSON output, eliminating
    the need for manual parsing and cleanup.
    """

    def __init__(self, schema: EnrichmentSchema):
        """
        Initialize enrichment processor with schema.

        Args:
            schema: EnrichmentSchema defining what to extract
        """
        self.schema = schema
        self._llm_service = None

    @property
    def llm_service(self):
        """Get LLM service from registry."""
        if self._llm_service is None:
            self._llm_service = ServiceRegistry.get("llm_service")
        return self._llm_service

    async def enrich_batch(
        self,
        items: list[tuple[str, dict[str, Any] | None]],
        runtime_categories: dict[str, list[str]] | None = None,
    ) -> list[dict[str, Any]]:
        """
        Enrich multiple documents in parallel.
        
        Args:
            items: List of (content, context) tuples
            runtime_categories: Runtime category overrides
            
        Returns:
            List of enrichment results (same order as input)
        """
        import asyncio
        
        tasks = [
            self.enrich(content, runtime_categories=runtime_categories, context=context)
            for content, context in items
        ]
        
        return await asyncio.gather(*tasks)

    async def enrich(
        self,
        content: str,
        runtime_categories: dict[str, list[str]] | None = None,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Extract structured metadata from content using LLM."""
        start_time = time.time()

        try:
            # Truncate if too long
            if len(content) > self.schema.max_content_length:
                content = content[: self.schema.max_content_length]

            # Build prompt and schema
            prompt = self._build_extraction_prompt(content, runtime_categories, context)
            json_schema = self._build_json_schema(runtime_categories)

            messages = [
                {
                    "role": "system",
                    "content": "You are a metadata extraction assistant. Return ONLY valid JSON.",
                },
                {"role": "user", "content": prompt},
            ]

            # Call LLM with strict schema enforcement
            try:
                completion = await self.llm_service.create_chat_completion(
                    messages=messages,
                    model=self.schema.model,
                    temperature=self.schema.temperature,
                    max_tokens=self.schema.max_tokens,
                    response_format={
                        "type": "json_schema",
                        "json_schema": {
                            "name": "enriched_metadata",
                            "schema": json_schema,
                            "strict": True,
                        },
                    },
                    stream=False,
                )
            except Exception:
                # Fallback to basic JSON mode
                completion = await self.llm_service.create_chat_completion(
                    messages=messages,
                    model=self.schema.model,
                    temperature=self.schema.temperature,
                    max_tokens=self.schema.max_tokens,
                    response_format={"type": "json_object"},
                    stream=False,
                )

            # Parse response
            metadata = json.loads(completion.choices[0].message.content)
            processing_time_ms = (time.time() - start_time) * 1000

            return {
                "metadata": metadata,
                "model_used": self.schema.model,
                "processing_time_ms": processing_time_ms,
                "success": True,
                "warnings": [],
                "failed_fields": [],
            }

        except Exception as e:
            logger.error(f"Enrichment failed: {e}", exc_info=True)
            
            # Fail clearly
            return {
                "metadata": {},
                "model_used": self.schema.model,
                "processing_time_ms": (time.time() - start_time) * 1000,
                "success": False,
                "warnings": [str(e)],
                "failed_fields": [f.name for f in self.schema.fields],
            }

    def _build_extraction_prompt(
        self,
        content: str,
        runtime_categories: dict[str, list[str]] | None,
        context: dict[str, Any] | None,
    ) -> str:
        """Build extraction prompt with XML structure for clarity."""
        parts = []

        # Context (optional)
        if context and self.schema.include_context:
            parts.append("<context>")
            parts.extend(f"{k}: {v}" for k, v in context.items())
            parts.append("</context>\n")

        # Content
        parts.append(f"<content>\n{content}\n</content>\n")

        # Instructions
        parts.append("<instructions>")
        parts.append("Extract these fields as JSON:\n")
        
        for field in self.schema.fields:
            parts.append(self._build_field_instruction(field, runtime_categories))
        
        parts.append("</instructions>")

        return "\n".join(parts)

    def _build_field_instruction(self, field: EnrichmentField, runtime_categories: dict[str, list[str]] | None) -> str:
        """Build instruction text for a single field."""
        # Get categories (runtime override or predefined)
        cats = (runtime_categories or {}).get(field.name) or field.categories

        if field.type == EnrichmentType.CATEGORY:
            if cats:
                cat_str = ", ".join(f'"{c}"' for c in cats)
                mode_text = "ONE" if field.category_mode == CategoryMode.SINGLE else "one or MORE"
                array_hint = " (return as array)" if field.category_mode == CategoryMode.MULTI else ""
                return f"- {field.name}: Select {mode_text} from [{cat_str}]{array_hint}"
            return f"- {field.name}: Assign category"

        if field.type == EnrichmentType.SENTIMENT:
            return f'- {field.name}: Sentiment ("positive", "negative", or "neutral")'

        if field.type == EnrichmentType.SUMMARY:
            return f"- {field.name}: Concise summary"

        if field.type == EnrichmentType.BOOLEAN:
            return f"- {field.name}: {field.prompt} (true/false)"

        if field.type == EnrichmentType.EXTRACTION:
            return f"- {field.name}: {field.prompt}"

        return f"- {field.name}: Extract info"

    def _build_json_schema(self, runtime_categories: dict[str, list[str]] | None) -> dict[str, Any]:
        """Build JSON schema for strict response formatting."""
        properties = {}
        required = []

        for field in self.schema.fields:
            cats = (runtime_categories or {}).get(field.name) or field.categories

            # Map field type to JSON schema
            if field.type == EnrichmentType.CATEGORY:
                if field.category_mode == CategoryMode.SINGLE:
                    properties[field.name] = {"type": "string", "enum": cats} if cats else {"type": "string"}
                else:
                    properties[field.name] = (
                        {"type": "array", "items": {"type": "string", "enum": cats}}
                        if cats
                        else {"type": "array", "items": {"type": "string"}}
                    )
            elif field.type == EnrichmentType.SENTIMENT:
                properties[field.name] = {"type": "string", "enum": ["positive", "negative", "neutral"]}
            elif field.type == EnrichmentType.BOOLEAN:
                properties[field.name] = {"type": "boolean"}
            else:  # SUMMARY, EXTRACTION
                properties[field.name] = {"type": "string"}

            if field.required:
                required.append(field.name)

        return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}





__all__ = ["EnrichmentProcessor"]

