"""
Enrichment Processor - Core LLM-based metadata extraction.

This is the low-level processor that handles LLM calls for enrichment.
For cached/retried enrichment, use EnrichmentService instead.

Usage:
    from framework.knowledge.enrichment import EnrichmentProcessor, EnrichmentSchema

    schema = EnrichmentSchema(fields=[...])
    processor = EnrichmentProcessor(schema)
    results = await processor.enrich_batch([
        ("content text", {"context": "value"}),
        ("another text", None),
    ])
"""

import json
from typing import Any

from framework.context.tool_context import get_tenant_id
from framework.knowledge.enrichment.models import EnrichmentSchema
from framework.llm.task_executor import OperationConfig, OperationItem, execute_operation
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class EnrichmentProcessor:
    """
    Core processor for LLM-based metadata extraction.

    This class provides direct LLM processing without caching or retry logic.
    For production use with caching/retry, use EnrichmentService instead.

    Attributes:
        schema: EnrichmentSchema defining fields to extract
    """

    def __init__(self, schema: EnrichmentSchema):
        """
        Initialize processor with enrichment schema.

        Args:
            schema: EnrichmentSchema defining what metadata to extract
        """
        self.schema = schema
        self.max_concurrent = 10

    async def enrich_batch(
        self,
        items: list[tuple[str, dict[str, Any] | None]],
        runtime_categories: dict[str, list[str]] | None = None,
    ) -> list[dict[str, Any]]:
        """
        Enrich multiple content items in batch.

        Args:
            items: List of (content, context) tuples where context is optional metadata
            runtime_categories: Optional category overrides for CATEGORY fields

        Returns:
            List of result dicts with structure:
            [
                {"success": True, "metadata": {...}, "warnings": [], "failed_fields": []},
                {"success": False, "metadata": {}, "warnings": [...], "failed_fields": [...]},
            ]
        """
        if not items:
            return []

        config = self._build_operation_config(items, runtime_categories)

        results = await execute_operation(
            config,
            tenant_id=get_tenant_id(),
            max_concurrent=self.max_concurrent,
        )

        formatted_results = []
        for record in results:
            if record["success"]:
                formatted_results.append(
                    {
                        "metadata": record["result"] if isinstance(record["result"], dict) else {},
                        "success": True,
                        "warnings": [],
                        "failed_fields": [],
                        "model_used": self.schema.model,
                        "cached": False,
                    }
                )
            else:
                formatted_results.append(
                    {
                        "metadata": {},
                        "success": False,
                        "warnings": [record["error"]] if record["error"] else [],
                        "failed_fields": [f.name for f in self.schema.fields],
                        "model_used": self.schema.model,
                        "cached": False,
                    }
                )

        logger.debug(
            f"Enrichment batch completed: {len(items)} items, "
            f"{sum(1 for r in formatted_results if r['success'])} successful"
        )
        return formatted_results

    async def enrich(
        self,
        content: str,
        context: dict[str, Any] | None = None,
        runtime_categories: dict[str, list[str]] | None = None,
    ) -> dict[str, Any]:
        """
        Enrich a single content item.

        Args:
            content: Content text to enrich
            context: Optional context metadata
            runtime_categories: Optional category overrides

        Returns:
            Result dict with structure:
            {"success": True, "metadata": {...}, "warnings": [], "failed_fields": []}
        """
        results = await self.enrich_batch(
            items=[(content, context)],
            runtime_categories=runtime_categories,
        )
        return (
            results[0]
            if results
            else {
                "metadata": {},
                "success": False,
                "warnings": ["No results returned"],
                "failed_fields": [f.name for f in self.schema.fields],
            }
        )

    def _build_operation_config(
        self,
        items: list[tuple[str, dict[str, Any] | None]],
        runtime_categories: dict[str, list[str]] | None,
    ) -> OperationConfig:
        """
        Build OperationConfig from schema and items.

        Args:
            items: List of (content, context) tuples
            runtime_categories: Optional category overrides

        Returns:
            OperationConfig ready for execute_operation()
        """
        # Build field extraction instructions
        field_definitions = [json.dumps(field.model_dump()) for field in self.schema.fields]
        instructions = "\n".join(field_definitions)

        system_prompt = (
            "You are a metadata extraction assistant. Extract structured metadata from the provided content. "
            "Return only valid JSON matching the requested field schema. "
            "Be concise and accurate."
        )

        user_template = (
            "{content}\n\n"
            "Extract the following fields as JSON:\n"
            f"{instructions}\n"
            "Return a JSON object with the field names as keys."
        )

        if runtime_categories:
            user_template += f"\n\nAvailable categories:\n{json.dumps(runtime_categories)}"

        # Build operation items
        operation_items = []
        for idx, (content, context) in enumerate(items):
            payload = {"content": content}
            if context:
                payload.update(context)
            operation_items.append(OperationItem(id=str(idx), payload=payload))

        return OperationConfig(
            operation="enrich",
            system_prompt=system_prompt,
            user_prompt_template=user_template,
            template_name=None,
            response_format={"type": "json_object"},
            model=self.schema.model,
            temperature=self.schema.temperature,
            max_tokens=self.schema.max_tokens,
            items=operation_items,
        )


__all__ = ["EnrichmentProcessor"]
