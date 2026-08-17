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

from typing import Any

from framework.context.tool_context import get_tenant_id
from framework.knowledge.enrichment.models import (
    CategoryMode,
    EnrichmentField,
    EnrichmentSchema,
    EnrichmentType,
)
from framework.llm.response_formats import strict_json_schema
from framework.llm.retry_manager import RetryManager
from framework.llm.task_executor import OperationConfig, OperationItem, execute_operation
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import RetryStrategy

logger = get_logger()


def _field_json_schema(field: EnrichmentField, runtime_categories: list[str] | None) -> dict[str, Any]:
    """Translate one EnrichmentField into a JSON Schema property definition."""
    if field.type == EnrichmentType.BOOLEAN:
        return {"type": "boolean"}
    if field.type == EnrichmentType.NUMERIC:
        return {"type": "number"}
    if field.type == EnrichmentType.CATEGORY:
        categories = runtime_categories or field.categories or []
        if field.category_mode == CategoryMode.MULTI:
            item: dict[str, Any] = {"type": "string"}
            if categories:
                item["enum"] = categories
            return {"type": "array", "items": item}
        prop: dict[str, Any] = {"type": "string"}
        if categories:
            prop["enum"] = categories
        return prop
    if field.type == EnrichmentType.SENTIMENT:
        return {"type": "string", "enum": ["positive", "neutral", "negative"]}
    # SUMMARY / EXTRACTION → free-form string
    return {"type": "string"}


def _build_enrichment_schema(
    schema: EnrichmentSchema,
    runtime_categories: dict[str, list[str]] | None,
) -> dict[str, Any]:
    """Build a strict json_schema response_format from the enrichment fields.

    Strict mode requires every declared property to appear in `required`,
    so we include all fields; the caller's downstream handling still honors
    each field's own `required` flag for its own validation.
    """
    runtime_categories = runtime_categories or {}
    properties = {field.name: _field_json_schema(field, runtime_categories.get(field.name)) for field in schema.fields}
    return strict_json_schema(
        "enrichment_extraction",
        properties=properties,
        required=[field.name for field in schema.fields],
    )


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

        # Wrap the whole-batch LLM call in retry/backoff so transient network or
        # provider-side rate-limit blips don't drop enrichment for the entire batch.
        # Per-item failures are already handled inside ``execute_operation`` and
        # surface as ``record["success"] == False``; only top-level transport
        # exceptions reach here, and those are exactly the ones worth retrying.
        retry_config = RetryManager.configure_retry(
            strategy=RetryStrategy.EXPONENTIAL,
            max_retries=3,
        )

        results = await RetryManager.execute_with_retry(
            execute_operation,
            retry_config,
            config,
            tenant_id=get_tenant_id(),
            max_concurrent=10,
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

        Each item's content is truncated to ``schema.max_content_length``
        characters before it enters the prompt, with a trailing
        ``[content truncated]`` marker so the LLM knows the text is cut off.

        Args:
            items: List of (content, context) tuples
            runtime_categories: Optional category overrides

        Returns:
            OperationConfig ready for execute_operation()
        """
        # Build a compact, human-readable list of fields for the prompt —
        # the LLM sees each field's intent; the JSON schema enforces shape.
        field_descriptions: list[str] = []
        for field in self.schema.fields:
            parts = [f"- {field.name} ({field.type.value})"]
            if field.prompt:
                parts.append(f": {field.prompt}")
            if field.type == EnrichmentType.CATEGORY:
                cats = (runtime_categories or {}).get(field.name) or field.categories or []
                if cats:
                    parts.append(f" [choose from: {', '.join(cats)}]")
                if field.category_mode == CategoryMode.MULTI:
                    parts.append(" (multi-select)")
            field_descriptions.append("".join(parts))
        instructions = "\n".join(field_descriptions)

        system_prompt = (
            "You are a metadata extraction assistant. Extract the requested fields from the "
            "provided content. Be concise and accurate."
        )

        user_template = f"{{content}}\n\nFields to extract:\n{instructions}"

        operation_items = []
        for idx, (content, context) in enumerate(items):
            if len(content) > self.schema.max_content_length:
                content = content[: self.schema.max_content_length] + "\n[content truncated]"
            payload = {"content": content}
            if context:
                payload.update(context)
            operation_items.append(OperationItem(id=str(idx), payload=payload))

        return OperationConfig(
            operation="enrich",
            system_prompt=system_prompt,
            user_prompt_template=user_template,
            template_name=None,
            response_format=_build_enrichment_schema(self.schema, runtime_categories),
            model=self.schema.model,
            temperature=self.schema.temperature,
            max_tokens=self.schema.max_tokens,
            items=operation_items,
        )


__all__ = ["EnrichmentProcessor"]
